#!/usr/bin/env python3
"""Isolated BookStack tenant lifecycle. Never prints subprocess output or secrets."""
import argparse, signal, hashlib, hmac, datetime, pty, select, termios, tarfile
import base64, contextlib, fcntl, json, os, re, secrets, shlex, shutil, subprocess, sys, tempfile, time, urllib.request
from html.parser import HTMLParser
from urllib.parse import urlsplit
from pathlib import Path
ROOT = Path('/home/flori/ventures2/bookstack/tenants')
HERE = Path(__file__).resolve().parent
IMAGE = 'lscr.io/linuxserver/bookstack:v26.12.1-ls307'
DB_IMAGE = 'mariadb:11.4@sha256:611a2fcc5fa7c6ceb8644c6f74b25ede004ff6c3a6b38c8f8c23d3bbf6c26430'
os.umask(0o077)
KEY = Path('/home/flori/ventures2/bookstack/work/.backup.key')
RESERVED = set(json.loads((HERE/'reserved-slugs.json').read_text()))

def valid_slug(slug):
    return bool(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{1,28}[a-z0-9])', slug)) and '--' not in slug and not slug.startswith('restore') and slug not in RESERVED


# Context-local so recovery's budget cannot leak into other lifecycle operations.
from contextvars import ContextVar
_command_deadline: ContextVar[float | None] = ContextVar('command_deadline', default=None)

def run(args, data=None):
    deadline = _command_deadline.get()
    budget = 180 if deadline is None else min(180, deadline-time.monotonic())
    if budget <= 0:
        raise RuntimeError('BookStack not running or readiness unconfirmed: recovery deadline exceeded')
    p = subprocess.run(['timeout','--foreground','--kill-after=10s',str(budget)+'s',*args], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode: raise RuntimeError('Command failed: ' + ' '.join(args[:4]))
    return p.stdout

def env_read(path):
    values = {}
    for line in path.read_text().splitlines():
        parts = shlex.split(line, comments=True)
        if parts and parts[0] == 'export': parts.pop(0)
        if not parts: continue
        if len(parts) != 1 or '=' not in parts[0]: raise ValueError('Unsupported env syntax')
        key, value = parts[0].split('=',1); values[key] = value
    return values

LIMITS = env_read(HERE / 'limits.env') if (HERE / 'limits.env').exists() else {}
TENANT_DOMAIN = os.environ.get('TENANT_DOMAIN') or LIMITS.get('TENANT_DOMAIN', 'wissen.app.mintapis.com')

def compose(path, *args, data=None):
    return run(['sudo','-n','docker','compose','--project-directory',str(path),'-p','wissen-'+path.name,'-f',str(path/'docker-compose.yml'),*args], data)

def valid_host(host):
    return (len(host) <= 253 and '.' in host and
            bool(re.fullmatch(r'[a-z0-9.-]+', host)) and
            all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                for label in host.split('.')))


def checked_hosts(hosts):
    result = []
    for host in hosts:
        if not valid_host(host): raise ValueError('Invalid host')
        if host not in result: result.append(host)
    return result


def read_aliases(path):
    source = path/'aliases'
    if not source.exists(): return []
    lines = [line.split('#', 1)[0].strip() for line in source.read_text().splitlines()]
    return checked_hosts([line for line in lines if line])


def canonical_host(path):
    if not (path/'.env').exists(): return checked_hosts([path.name+'.'+TENANT_DOMAIN])[0]
    url = env_read(path/'.env').get('APP_URL', '')
    # Accept only a bare HTTPS origin; never interpolate URL syntax into Traefik.
    if not url.startswith('https://'): raise ValueError('Invalid canonical APP_URL')
    return checked_hosts([url[len('https://'):]])[0]


def config(path, public=True, preserve=False):
    slug = path.name; host = canonical_host(path); router='wissen-'+slug
    hosts = checked_hosts([host, *read_aliases(path)])
    rule = ' || '.join('Host(`'+name+'`)' for name in hosts)
    app = dict(image=IMAGE, restart='unless-stopped', mem_limit='512m', environment={'PUID':'1000','PGID':'1000','TZ':'UTC','APP_URL':'${APP_URL}','APP_KEY':'${APP_KEY}','DB_HOST':'db','DB_PORT':'3306','DB_USERNAME':'bookstack','DB_PASSWORD':'${DB_PASSWORD}','DB_DATABASE':'bookstack'}, volumes=['./bookstack:/config'], depends_on={'db':{'condition':'service_healthy'}}, networks=['private'])
    db = dict(image=DB_IMAGE, restart='unless-stopped',mem_limit='512m', environment={'MARIADB_DATABASE':'bookstack','MARIADB_USER':'bookstack','MARIADB_PASSWORD':'${DB_PASSWORD}','MARIADB_ROOT_PASSWORD':'${DB_ROOT_PASSWORD}'},volumes=['./database:/var/lib/mysql'],networks=['private'],healthcheck={'test':['CMD','healthcheck.sh','--connect','--innodb_initialized'],'interval':'5s','timeout':'5s','retries':60}, command=['--innodb-buffer-pool-size=128M','--max-connections=50'])
    networks = {'private':{'name':router+'-internal','internal':True}}
    if public:
        app['networks'].append('coolify'); networks['coolify']={'external':True,'name':'coolify'}
        labels={'traefik.enable':'true','traefik.docker.network':'coolify',f'traefik.http.services.{router}.loadbalancer.server.port':'80',f'traefik.http.middlewares.{router}-redirect.redirectscheme.scheme':'https'}
        for scheme in ['http','https']:
            prefix=f'traefik.http.routers.{router}-{scheme}'
            labels.update({prefix+'.rule':rule,prefix+'.entrypoints':scheme,prefix+'.service':router})
            if scheme=='https': labels.update({prefix+'.tls':'true',prefix+'.tls.certresolver':'letsencrypt'})
            else: labels[prefix+'.middlewares']=router+'-redirect'
        app['labels']=labels
    else: app['labels']={'traefik.enable':'false'}
    document={'services':{'bookstack':app,'db':db},'networks':networks}
    harden_network(document, slug, public)
    if preserve:
        # Host maintenance must not upgrade images, reset settings or change volumes/DB.
        document = json.loads((path/'docker-compose.yml').read_text())
        labels = document['services']['bookstack']['labels']
        for scheme in ('http', 'https'):
            labels[f'traefik.http.routers.{router}-{scheme}.rule'] = rule
    (path/'docker-compose.yml').write_text(json.dumps(document,indent=2)+'\n')

def host_command(path, action, args):
    parser = argparse.ArgumentParser(prog='tenant.py '+action+' '+path.name)
    if action == 'aliases':
        group = parser.add_mutually_exclusive_group()
        group.add_argument('--set')
        group.add_argument('--add')
        group.add_argument('--remove')
        group.add_argument('--list', action='store_true')
    else:
        parser.add_argument('host')
        parser.add_argument('--keep-old-as-alias', action='store_true')
    options = parser.parse_args(args)
    if not all((path/name).is_file() for name in ('.initialized', '.env', 'docker-compose.yml')):
        raise ValueError('Host maintenance requires an initialized tenant with env and Compose')
    host = canonical_host(path)
    aliases = read_aliases(path)
    if action == 'aliases':
        if options.set is None and options.add is None and options.remove is None:
            for alias in aliases: print(alias)
            return
        if options.set is not None:
            aliases = checked_hosts(options.set.split(',') if options.set else [])
        elif options.add is not None:
            aliases = checked_hosts([*aliases, options.add])
        else:
            checked_hosts([options.remove])
            aliases = [alias for alias in aliases if alias != options.remove]
    else:
        new_host = checked_hosts([options.host])[0]
        if options.keep_old_as_alias: aliases = checked_hosts([*aliases, host])
        host = new_host
    aliases = [alias for alias in aliases if alias != host]
    if action != 'aliases' or options.remove is None:
        requested = checked_hosts([host, *aliases])
        for other in sorted(ROOT.iterdir()):
            # Hidden directories hold operator metadata (locks, destroy requests).
            if other.name.startswith('.') or not other.is_dir() or other.resolve() == path.resolve():
                continue
            occupied = checked_hosts([canonical_host(other), *read_aliases(other)])
            for candidate in requested:
                if candidate in occupied:
                    raise ValueError(f'Host {candidate} already belongs to tenant {other.name}')
    # Keep originals if local regeneration fails; never run down or a DB command.
    originals = {name: (path/name).read_bytes() if (path/name).exists() else None
                 for name in ('aliases', '.env', 'docker-compose.yml')}
    try:
        (path/'aliases').write_text(''.join(alias+'\n' for alias in aliases))
        if action == 'rehost':
            lines = (path/'.env').read_text().splitlines(keepends=True)
            lines = ['APP_URL=https://'+host+'\n' if re.match(r'^\s*(?:export\s+)?APP_URL=', line) else line for line in lines]
            (path/'.env').write_text(''.join(lines))
        config(path, preserve=True)
    except BaseException:
        for name, original in originals.items():
            if original is None: (path/name).unlink(missing_ok=True)
            else: (path/name).write_bytes(original)
        raise
    if action == 'aliases': print('ALIASES restart required: bookstack', flush=True)
    # --no-deps is essential: bookstack depends_on db, which must stay untouched.
    compose(path, 'up', '-d', '--no-deps', 'bookstack')
    print(('REHOSTED ' if action == 'rehost' else 'ALIASES updated ')+host)


def harden_network(document, slug, public=True):
    """Only the app joins the proxy bridge; never modify the shared bridge."""
    document['networks']={'private':{'name':'wissen-'+slug+'-internal','internal':True}}
    if public:
        document['networks']['coolify']={'external':True,'name':'coolify'}
    for name in ('bookstack','db'):
        service=document['services'][name]
        service['networks']=['private'] + (['coolify'] if name=='bookstack' and public else [])
        service.pop('network_mode',None)
        service.pop('ports',None)
        service.pop('cap_add',None)
        service['privileged']=False
        options=[v for v in service.get('security_opt',[]) if not v.startswith('no-new-privileges')]
        service['security_opt']=options+['no-new-privileges:true']
        labels=service.setdefault('labels',{})
        labels['com.wissen.tenant']=slug
        labels['com.wissen.isolation']='private-database-shared-proxy'
        if name=='db' or not public: labels['traefik.enable']='false'
        else: labels['traefik.docker.network']='coolify'


def migrate_network(path):
    """Preserve credentials, data, images and app settings; rollback on failure."""
    if not (path/'.initialized').exists():
        raise ValueError('Network migration requires an initialized tenant')
    target=path/'docker-compose.yml'
    original=target.read_bytes()
    document=json.loads(original)
    harden_network(document,path.name)
    # Validate without stopping the tenant or exposing resolved secrets.
    candidate=path/'.network-candidate.json'
    candidate.write_text(json.dumps(document,indent=2)+'\n')
    try:
        run(['sudo','-n','docker','compose','--project-directory',str(path),
             '-f',str(candidate),'config','--quiet'])
    finally:
        candidate.unlink(missing_ok=True)
    expected=content(path)
    started=time.monotonic()
    try:
        compose(path,'down','--remove-orphans')
        target.write_text(json.dumps(document,indent=2)+'\n')
        compose(path,'up','-d')
        ready_internal(path)
        public_ready(env_read(path/'.env')['APP_URL'])
        if content(path)!=expected: raise RuntimeError('Content changed during migration')
    except BaseException:
        # Remove the new network before restoring the old Compose definition.
        try: compose(path,'down','--remove-orphans')
        finally:
            target.write_bytes(original)
            compose(path,'up','-d')
        raise
    print('MIGRATED '+path.name+' pages='+expected['pages']+' elapsed_seconds='+str(round(time.monotonic()-started,1)))


def php(path, code, payload=None):
    # Payload passes only through stdin, never argv or Docker environment metadata.
    script="require '/app/www/vendor/autoload.php'; $app=require '/app/www/bootstrap/app.php'; $app->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); "+code
    return compose(path,'exec','-T','-u','1000:1000','-w','/app/www','bookstack','php','-r',script,data=json.dumps(payload or {}).encode())

def ready_internal(path):
    for _ in range(120):
        try:
            php(path,"$m=app('migrator'); $pending=array_diff(array_keys($m->getMigrationFiles(database_path('migrations'))),$m->getRepository()->getRan()); if(count($pending)) {exit(1);} echo 'ready';")
            return
        except RuntimeError: time.sleep(5)
    raise RuntimeError('BookStack initialization timed out')

def public_ready(url):
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url+'/login',timeout=10) as r:
                body=r.read()
                if r.status==200 and (b'BookStack' in body or (b'name="_token"' in body and b'/login"' in body)): return
        except Exception: pass
        time.sleep(5)
    raise RuntimeError('HTTPS login readiness timed out')

def seed_starter_book(path, email):
    """Safe to repeat during initial bootstrap; never called by resume."""
    php(path, r'''
$v=json_decode(stream_get_contents(STDIN),true);
auth()->setUser(BookStack\Users\Models\User::where('email',$v['email'])->firstOrFail());
Illuminate\Support\Facades\DB::transaction(function() {
$b=BookStack\Entities\Models\Book::where('name','Team handbook')->first();
if (!$b) $b=app(BookStack\Entities\Repos\BookRepo::class)->create(['name'=>'Team handbook','description'=>'A home for your team knowledge.']);
if (!$b->pages()->where('name','How to use this wiki')->exists()) {
$repo=app(BookStack\Entities\Repos\PageRepo::class);
$draft=$repo->getNewDraftPage($b);
$repo->publishDraft($draft,['name'=>'How to use this wiki','editor'=>'wysiwyg','html'=>'<h1>Welcome to your team wiki</h1><p>Keep useful knowledge here and update it as your team learns.</p><h2>Books, chapters and pages</h2><p>Books group a topic, optional chapters organize sections, and pages hold the actual content. Edit this handbook or create a book for each project.</p><h2>Roles and access</h2><p>Ask your workspace administrator to invite teammates and assign BookStack roles. Check book permissions before adding sensitive information.</p><h2>Find answers</h2><p>Use the search bar to find pages across the books you can access. Clear titles and tags help everyone find answers.</p><h2>Document intake in BookHost</h2><p>Open Document intake in your BookHost dashboard, upload a PDF, DOCX, Markdown or text file, and choose a book. Review the AI suggestion against the source. A team owner or admin approves publication; uploaded documents are not published automatically.</p>']);
}
});
''', {'email': email})

def provision(path,email):
    if not re.fullmatch(r'[^\s@\x00-\x1f]+@[^\s@\x00-\x1f]+\.[^\s@\x00-\x1f]+',email): raise ValueError('Invalid admin email')
    ef=path/'.env'
    fresh=not ef.exists()
    if fresh:
        values={'APP_URL':'https://'+path.name+'.'+TENANT_DOMAIN,'APP_KEY':'base64:'+base64.b64encode(secrets.token_bytes(32)).decode(),'DB_PASSWORD':secrets.token_hex(32),'DB_ROOT_PASSWORD':secrets.token_hex(32),'BOOKSTACK_ADMIN_EMAIL':email,'BOOKSTACK_ADMIN_PASSWORD':secrets.token_urlsafe(24)}
        ef.write_text(''.join(k+'='+shlex.quote(v)+'\n' for k,v in values.items())); ef.chmod(0o600)
    if not fresh:
        if not (path/'.initialized').exists() or not (path/'docker-compose.yml').exists():
            raise ValueError('Incomplete existing tenant requires operator repair')
        compose(path,'up','-d'); ready_internal(path); public_ready(env_read(ef)['APP_URL'])
        print('RESUMED '+path.name)
        return
    values=env_read(ef); config(path)
    # Bootstrap without public routing so default credentials are never exposed.
    config(path,False) if not (path/'.initialized').exists() else None
    compose(path,'up','-d'); ready_internal(path)
    if not (path/'.initialized').exists():
        php(path,"$v=json_decode(stream_get_contents(STDIN),true); $u=BookStack\\Users\\Models\\User::where('email','admin@admin.com')->first(); if (!$u) {$u=BookStack\\Users\\Models\\User::where('email',$v['email'])->firstOrFail();} $u->email=$v['email']; $u->password=Illuminate\\Support\\Facades\\Hash::make($v['secret']); $u->save();",{'email':values['BOOKSTACK_ADMIN_EMAIL'],'secret':values['BOOKSTACK_ADMIN_PASSWORD']})
        seed_starter_book(path, values['BOOKSTACK_ADMIN_EMAIL'])
        # BookStack 26.12 starts new instances on its new editor (wysiwyg2024),
        # whose pages Live Edit cannot open. Admins can still switch it.
        php(path, "setting()->put('app-editor','wysiwyg');")
        (path/'.initialized').touch()
        try:
            backup(path, hot=True)
        except Exception:
            print('FIRST-BACKUP ERROR '+path.name, file=sys.stderr)
    config(path); compose(path,'up','-d'); public_ready(values['APP_URL'])
    print('RUNNING '+values['APP_URL'])

def sql(path,query):
    return compose(path,'exec','-T','db','sh','-c','MYSQL_PWD="$MARIADB_PASSWORD" exec mariadb -ubookstack bookstack -N -B',data=query.encode()).decode().strip()

def ensure_key():
    if not KEY.exists():
        try:
            with KEY.open('x') as f: f.write(secrets.token_hex(32)+'\n')
        except FileExistsError: pass
    KEY.chmod(0o600)

def crypt(src, dst, decrypt=False):
    ensure_key()
    if (src.suffix == '.age') if decrypt else bool(shutil.which('age')):
        # script supplies /dev/tty to age while keeping the passphrase out of argv/env.
        command='age '+('-d' if decrypt else '-p')+' -o '+shlex.quote(str(dst))+' '+shlex.quote(str(src))
        payload=KEY.read_bytes().strip()+b'\n'+(b'' if decrypt else KEY.read_bytes().strip()+b'\n')
        run(['script','-qec',command,'/dev/null'],data=payload)
    else:
        run(['openssl','enc','-aes-256-cbc','-pbkdf2','-salt',*(['-d'] if decrypt else []),'-pass','file:'+str(KEY),'-in',str(src),'-out',str(dst)])

def retention(path):
    backups=path/'backups'
    if not backups.exists(): return
    cutoff=time.time()-7*86400
    for old in backups.iterdir():
        try: stamp=datetime.datetime.strptime(old.name[:16],'%Y%m%dT%H%M%SZ').replace(tzinfo=datetime.timezone.utc).timestamp()
        except ValueError: stamp=old.stat().st_mtime
        if stamp < cutoff or (old.name.startswith('.tmp-') and old.stat().st_mtime < time.time()-86400):
            run(['sudo','-n','rm','-rf','--',str(old)])

def content(path):
    upload_roots=[('www/uploads',path/'bookstack'/'www'/'uploads'),('files',path/'bookstack'/'files')]
    files=[]
    for prefix,uploads in upload_roots:
        if uploads.exists():
            for item in sorted(p for p in uploads.rglob('*') if p.is_file()):
                files.append({'path':prefix+'/'+str(item.relative_to(uploads)),'bytes':item.stat().st_size,'sha256':hashlib.sha256(item.read_bytes()).hexdigest()})
    tables={}
    for table in ('attachments','images'):
        rows=sql(path,f"SELECT COUNT(*) FROM {table};")
        digest=sql(path,f"SELECT SHA2(COALESCE(GROUP_CONCAT(CONCAT_WS('|',id,name,path,uploaded_to) ORDER BY id SEPARATOR '\\n'),''),256) FROM {table};")
        tables[table]={'count':rows,'sha256':digest}
    return { 'pages':sql(path,"SELECT COUNT(*) FROM entities WHERE type='page';"),
             'books':sql(path,"SELECT COUNT(*) FROM entities WHERE type='book';"),
             'book_titles':sql(path,"SELECT name FROM entities WHERE type='book' ORDER BY id;"),
             'latest_page':sql(path,"SELECT name FROM entities WHERE type='page' ORDER BY updated_at DESC,id DESC LIMIT 1;"),
             'uploads':files,'tables':tables }

def fingerprint(path):
    """Return content plus database markers that change on writes."""
    result={'content':content(path)}
    queries={
        'activities':"SELECT COUNT(*), COALESCE(MAX(id),'') FROM activities;",
        'page_revisions':"SELECT COUNT(*), COALESCE(MAX(id),'') FROM page_revisions;",
        'entities':"SELECT COALESCE(MAX(updated_at),'') FROM entities;",
        'attachments':"SELECT COALESCE(MAX(updated_at),'') FROM attachments;",
        'images':"SELECT COALESCE(MAX(updated_at),'') FROM images;",
    }
    for name,query in queries.items():
        values=sql(path,query).split('\t')
        if name in {'activities','page_revisions'}:
            result[name]={'count':values[0] if values else '', 'max_id':values[1] if len(values)>1 else ''}
        else:
            result[name]={'max_updated_at':values[0] if values else ''}
    return result

def uploads_match(archived, live):
    """Compare upload hash lists by path, independent of listing order."""
    key=lambda items: sorted((i['path'],i['bytes'],i['sha256']) for i in (items or []))
    return key(archived)==key(live)

def archive_upload_hashes(archive):
    """Hash upload files directly from the generated gzip tar stream."""
    files=[]
    with tarfile.open(archive,'r:gz') as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            name=member.name
            if name.startswith('bookstack/www/uploads/'):
                relative='www/uploads/'+name[len('bookstack/www/uploads/'):]
            elif name.startswith('bookstack/files/'):
                relative='files/'+name[len('bookstack/files/'):]
            else:
                continue
            source=tar.extractfile(member)
            if source is None:
                raise RuntimeError('Unable to read upload from backup archive')
            digest=hashlib.sha256()
            size=0
            while True:
                chunk=source.read(1024*1024)
                if not chunk: break
                digest.update(chunk); size+=len(chunk)
            files.append({'path':relative,'bytes':size,'sha256':digest.hexdigest()})
    return sorted(files,key=lambda item:item['path'])

def restore_http_probe(path):
    """Probe the isolated app only from a short-lived container on its private network."""
    sql(path,"INSERT INTO settings (setting_key,value,type,created_at,updated_at) VALUES ('app-public','true','boolean',NOW(),NOW()) ON DUPLICATE KEY UPDATE value='true',updated_at=NOW();")
    cid=compose(path,'ps','-q','bookstack').decode().strip()
    if not cid: raise RuntimeError('Restore HTTP probe has no BookStack container')
    networks=json.loads(run(['sudo','-n','docker','inspect','-f','{{json .NetworkSettings.Networks}}',cid]).decode())
    network=next(iter(networks))
    def curl(args):
        deadline=time.monotonic()+60
        while True:
            try: return run(['sudo','-n','docker','run','--rm','--network',network,'curlimages/curl:8.10.1',*args]).decode('utf-8','replace')
            except RuntimeError:
                if time.monotonic()>=deadline: raise
                time.sleep(2)
    login=curl(['-fsS','-D','-','http://bookstack/login'])
    status=login.splitlines()[0] if login else ''
    title=re.search(r'<title[^>]*>\s*(.*?)\s*</title>',login,re.I|re.S)
    if not status.startswith('HTTP/') or ' 200 ' not in status or not title or not title.group(1).strip():
        raise RuntimeError('Restore HTTP login probe failed')
    # Skip the recycle bin: a trashed page still sits in `entities`, but its URL
    # answers 404, and curl -f then fails the whole restore check. Moving one
    # stale book out of the demo on 2026-09-11 was enough to make every demo
    # restore fail until this was noticed.
    page=sql(path,"SELECT p.id,p.name,p.slug,b.slug FROM entities p JOIN entities b ON b.id=p.book_id AND b.type='book' WHERE p.type='page' AND p.deleted_at IS NULL AND b.deleted_at IS NULL ORDER BY p.updated_at DESC,p.id DESC LIMIT 1;").splitlines()[0].split('\t')
    page_body=curl(['-fsS','http://bookstack/books/'+page[3]+'/page/'+page[2]])
    page_title=re.search(r'<title[^>]*>\s*(.*?)\s*</title>',page_body,re.I|re.S)
    heading=PageHeadingParser()
    heading.feed(page_body)
    heading_text=' '.join(''.join(heading.parts).split())
    if not page_title or not page_title.group(1).strip() or ' '.join(page[1].split()) not in heading_text:
        raise RuntimeError('Restore HTTP page probe failed')
    image_url=sql(path,"SELECT url FROM images ORDER BY id LIMIT 1;")
    image_result='not-run'
    if image_url:
        image_path=urlsplit(image_url).path or image_url
        headers=curl(['-fsS','-D','-','-o','/dev/null','http://bookstack'+image_path])
        if ' 200 ' not in (headers.splitlines()[0] if headers else '') or not re.search(r'content-type:\s*image/png\s*$',headers,re.I|re.M):
            raise RuntimeError('Restore HTTP image probe failed')
        image_result='200 image/png'
    return {'login':'200 '+title.group(1).strip(),'page':'200 '+page[1],'image':image_result}

class PageHeadingParser(HTMLParser):
    """Collect visible text from h1 elements, decoding HTML character references."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth=0
        self.parts=[]
    def handle_starttag(self, tag, attrs):
        if tag.lower()=='h1': self.depth+=1
    def handle_endtag(self, tag):
        if tag.lower()=='h1' and self.depth: self.depth-=1
    def handle_data(self, data):
        if self.depth: self.parts.append(data)

def service_recovered(path):
    """Read-only local HTTP/DB readiness; never enable public access as restore does."""
    deadline=time.monotonic()+60
    token=_command_deadline.set(deadline)
    try:
        while True:
            if time.monotonic()>=deadline:
                raise RuntimeError('BookStack not running or readiness unconfirmed: recovery deadline exceeded')
            try:
                if b'bookstack' not in compose(path,'ps','--status','running','--services').splitlines():
                    raise RuntimeError('BookStack not running')
                if time.monotonic()>=deadline:
                    raise RuntimeError('BookStack not running or readiness unconfirmed: recovery deadline exceeded')
                body=compose(path,'exec','-T','bookstack','curl','--fail','--silent',
                             '--show-error','--max-time','5','http://127.0.0.1/login')
                if b'name="_token"' not in body or b'/login"' not in body:
                    raise RuntimeError('BookStack login not ready')
                return
            except RuntimeError:
                remaining=deadline-time.monotonic()
                if remaining<=0: raise
                time.sleep(min(2,remaining))
    finally:
        _command_deadline.reset(token)


def backup(path, hot=False, keep=False, nightly=False):
    if nightly or (not hot and not keep):
        retention(path)
    hot = hot or nightly
    if b'bookstack' not in compose(path,'ps','--status','running','--services').splitlines():
        print('BACKUP SKIP suspended '+path.name); return
    ensure_key()
    dest=path/'backups'; dest.mkdir(exist_ok=True)
    name=time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())
    attempts = 3 if nightly else (2 if hot else 1)
    for attempt in range(attempts):
        stage=Path(tempfile.mkdtemp(prefix='.tmp-',dir=dest))
        encrypted=stage/('snapshot.age' if shutil.which('age') else 'snapshot.enc')
        stopped=False
        try:
            if not hot:
                compose(path,'stop','bookstack'); stopped=True
            before=fingerprint(path) if hot else None
            (stage/'database.sql').write_bytes(compose(path,'exec','-T','db','sh','-c','MYSQL_PWD="$MARIADB_PASSWORD" exec mariadb-dump -ubookstack --single-transaction --routines --triggers bookstack'))
            run(['sudo','-n','tar','-czf',str(stage/'bookstack.tar.gz'),'-C',str(path),'bookstack'])
            after=fingerprint(path) if hot else None
            archive_hashes=archive_upload_hashes(stage/'bookstack.tar.gz') if hot else None
            live_hashes=after['content']['uploads'] if hot else None
            if hot and (after != before or not uploads_match(archive_hashes, live_hashes)):
                if attempt < attempts - 1:
                    continue
                if nightly:
                    print('BACKUP FALLBACK cold '+path.name+' after 3 hot attempts')
                    return backup(path, keep=True)
                raise RuntimeError('hot-inconsistent')
            metadata=dict(after['content']) if hot else content(path)
            metadata['mode']='hot' if hot else 'cold'
            metadata['consistency']='verified'
            if hot: metadata['fingerprint']=after
            (stage/'content.json').write_text(json.dumps(metadata))
            shutil.copy2(path/'.env',stage/'.env'); shutil.copy2(path/'docker-compose.yml',stage/'docker-compose.yml')
            run(['tar','-cf',str(stage/'snapshot.tar'),'-C',str(stage),'database.sql','content.json','bookstack.tar.gz','.env','docker-compose.yml'])
            crypt(stage/'snapshot.tar',encrypted)
            # Authenticate both formats before decryption (CBC itself is not authenticated).
            tag=hmac.new(KEY.read_bytes(),encrypted.read_bytes(),hashlib.sha256).hexdigest()
            final=dest/(name+encrypted.suffix)
            final.with_suffix(final.suffix+'.hmac').write_text(tag)
            encrypted.rename(final)
            # An archive receipt is not a service-recovery receipt.
            print('BACKUP ARCHIVE '+('hot' if hot else 'cold')+' '+str(final), flush=True)
        except Exception as exc:
            print('BACKUP ERROR '+('hot-inconsistent ' if str(exc)=='hot-inconsistent' else '')+path.name, file=sys.stderr)
            raise
        finally:
            try:
                if stopped:
                    try:
                        compose(path,'start','bookstack')
                        # Probe from inside the tenant, independent of public DNS.
                        service_recovered(path)
                    except Exception as exc:
                        print('BACKUP ERROR recovery '+path.name, file=sys.stderr, flush=True)
                        raise RuntimeError('Backup service recovery failed: '+path.name) from exc
            finally:
                run(['sudo','-n','rm','-rf','--',str(stage)])
        print('BACKUP '+('hot' if hot else 'cold')+' '+str(final))
        return final

def retarget_image(compose, image):
    """Point the BookStack service at another image, for an upgrade rehearsal.

    The landing page promises we handle security updates, and the image tag is
    pinned in one line. Rehearsing an upgrade means running a customer's own
    data against the new image in isolation first, so BookStack's migrations run
    somewhere harmless before they run on a wiki someone depends on.
    """
    if not re.fullmatch(r'lscr\.io/linuxserver/bookstack:[A-Za-z0-9._-]+', image or ''):
        raise ValueError('Refusing an image that is not a linuxserver BookStack tag')
    named = [name for name, service in compose['services'].items()
             if 'bookstack' in str(service.get('image', ''))]
    if len(named) != 1:
        raise ValueError('Cannot identify the BookStack service')
    compose['services'][named[0]]['image'] = image
    return named[0]


def restore(path, src=None, image=None):
    choices=[Path(src)] if src is not None else sorted(p for p in (path/'backups').iterdir() if p.suffix in {'.age','.enc'} and p.with_suffix(p.suffix+'.hmac').exists())
    if not choices: raise ValueError('No complete encrypted backup')
    src=choices[-1]
    if not hmac.compare_digest(hmac.new(KEY.read_bytes(),src.read_bytes(),hashlib.sha256).hexdigest(),src.with_suffix(src.suffix+'.hmac').read_text()):
        raise ValueError('Backup authentication failed')
    tmp=ROOT/('restore-'+path.name+'-'+secrets.token_hex(4)); tmp.mkdir()
    try:
        crypt(src,tmp/'snapshot.tar',True)
        run(['tar','-xf',str(tmp/'snapshot.tar'),'-C',str(tmp)])
        # Preserve backed-up images/config; remove all public routing and networks.
        saved=json.loads((tmp/'docker-compose.yml').read_text())
        saved['networks']={'private':{'internal':True}}
        for service in saved['services'].values():
            service['networks']=['private']; service['labels']={'traefik.enable':'false'}
            service.pop('ports',None); service.pop('container_name',None)
        if image: print('REHEARSAL image='+image+' service='+retarget_image(saved,image))
        (tmp/'docker-compose.yml').write_text(json.dumps(saved))
        run(['sudo','-n','tar','-xzf',str(tmp/'bookstack.tar.gz'),'-C',str(tmp)])
        compose(tmp,'up','-d','--wait','db'); sql(tmp,(tmp/'database.sql').read_text())
        expected=json.loads((tmp/'content.json').read_text()); actual=content(tmp)
        # Legacy archives (before hot backups) carry no metadata; newer ones must be marked verified.
        if 'mode' in expected or 'consistency' in expected:
            if expected.get('mode') not in {'hot','cold'} or expected.get('consistency') != 'verified':
                raise RuntimeError('Backup metadata invalid')
        expected_content={k:v for k,v in expected.items() if k not in {'mode','consistency','fingerprint'}}
        compare_keys=expected_content.keys()
        if {k:actual[k] for k in compare_keys}!=expected_content: raise RuntimeError('Restored content mismatch')
        compose(tmp,'up','-d'); ready_internal(tmp)
        after=content(tmp)
        if {k:after[k] for k in compare_keys}!=expected_content: raise RuntimeError('Restored content changed after startup')
        probe=restore_http_probe(tmp)
        print('RESTORE OK '+json.dumps({'content':actual,'http':probe},ensure_ascii=False))
    finally:
        try:
            if (tmp/'docker-compose.yml').exists(): compose(tmp,'down','--remove-orphans')
        finally: run(['sudo','-n','rm','-rf','--',str(tmp)])

def purge(path, now=False):
    marker=path/'.destroy_requested_at'
    if not now and (not marker.exists() or time.time()-float(marker.read_text()) < 30*86400):
        print('PURGE deferred '+path.name); return
    if (path/'.contract_end_destroy').exists():
        requests=path.parent/'.destroy-requests'; requests.mkdir(exist_ok=True)
        target=requests/path.name; temporary=target.with_name(target.name+'.tmp')
        with temporary.open('w') as output:
            output.write(marker.read_text()); output.flush(); os.fsync(output.fileno())
        os.replace(temporary,target)
        directory=os.open(requests,os.O_RDONLY)
        try: os.fsync(directory)
        finally: os.close(directory)
    compose(path,'down','--remove-orphans')
    run(['sudo','-n','rm','-rf','--',str(path)])
    print('PURGED '+path.name)

def main():
    action=sys.argv[1]; slug=sys.argv[2]
    if not valid_slug(slug) and not (slug=='demo' and (ROOT/slug/'.initialized').exists()): raise ValueError('Invalid or reserved slug')
    ROOT.mkdir(parents=True,exist_ok=True); path=ROOT/slug
    if path.is_symlink(): raise ValueError('Symlink tenant refused')
    if action=='provision': path.mkdir(mode=0o700,exist_ok=True)
    if not path.is_dir(): raise ValueError('Unknown tenant')
    locks=ROOT/'.locks'; locks.mkdir(exist_ok=True)
    with (locks/(slug+'.lock')).open('w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if (path/'.import-quarantine.json').exists() and action in ('provision','deprovision','destroy','purge','migrate-network'):
            raise RuntimeError('Tenant quarantined after incomplete import; validate recovery and clear marker first')
        if action=='provision':
            if (path/'.destroy_requested_at').exists() or (ROOT/'.destroy-requests'/slug).exists(): raise ValueError('Tenant marked for destruction')
            def interrupted(*_): raise RuntimeError('Provisioning interrupted')
            signal.signal(signal.SIGTERM,interrupted)
            try: provision(path,sys.argv[3] if len(sys.argv)>3 else 'admin@'+slug+'.'+TENANT_DOMAIN)
            except BaseException:
                signal.signal(signal.SIGTERM,signal.SIG_IGN)
                if (path/'docker-compose.yml').exists(): compose(path,'down','--remove-orphans')
                raise
        elif action in ('aliases', 'rehost'): host_command(path, action, sys.argv[3:])
        elif action=='migrate-network': migrate_network(path)
        elif action=='deprovision': compose(path,'down')
        elif action=='destroy':
            if sys.argv[3:]==['--now','--yes']: purge(path,True)
            elif not sys.argv[3:]:
                marker=path/'.destroy_requested_at'
                if not marker.exists(): marker.write_text(str(time.time()))
                requests=ROOT/'.destroy-requests'; requests.mkdir(exist_ok=True)
                (requests/slug).write_text(marker.read_text())
                compose(path,'down'); print('DESTROY MARKED '+slug)
            else: raise ValueError('Use destroy <slug> or destroy <slug> --now --yes')
        elif action=='purge': purge(path)
        elif action=='retention': retention(path)
        elif action=='backup':
            backup(path, hot='--hot' in sys.argv[3:], keep='--no-retention' in sys.argv[3:], nightly='--nightly' in sys.argv[3:])
        elif action=='restore-test': restore(path)
        elif action=='upgrade-rehearsal':
            restore(path, image=(sys.argv[3] if len(sys.argv)>3 else IMAGE))
        else: raise ValueError('Unknown action')
if __name__=='__main__':
    try: main()
    except Exception as exc:
        print('ERROR '+str(exc) if isinstance(exc,(RuntimeError,ValueError)) else 'ERROR operation failed; inspect tenant locally',file=sys.stderr); sys.exit(1)
