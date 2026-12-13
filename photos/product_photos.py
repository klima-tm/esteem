"""Read-only Dropbox tag search and prepared native photo replies. No recipient API."""
import base64
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

STATE = Path('/root/projects/esteem/photos/state')
# Built by tag_index.py every few minutes; an older file is ignored and Dropbox is searched directly.
INDEX_NAME, INDEX_MAX_AGE = 'tag-index.json', 6 * 3600
ROOT = '/Products Esteem'
MAX_PHOTO_BYTES = 8 * 1024 * 1024
PREFIX = '\x1eESTEEM_PHOTOS_V1:'
PRODUCTS = set('mats bag suitcase suitbag trunk trunkbox luggage keycase watchcase pillow seatscape wallet notebook statuette shoehorn beltplugs nametag pets booster seat shell painting helmet keybox template iphonecase backpack other'.split())
MODELS = set('lusso corsa corsamini corsapro martello diamante elegantemini elegante monte laptop business cosmetic shoebag 2d 3d'.split())
MATERIALS = set('leather alcantara wool velour carbon exotic'.split())
COLORS = set('red black blue purple yellow white grey green orange brown pink'.split())
EXCLUDED = {'ai', 'before', 'china', 'design', 'template'}
MAT_PRODUCTS = {'mats', 'trunk'}
MAT_FORBIDDEN = {'exotic', 'naturalleather', 'genuineleather', 'crocodile', 'python'}
IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif', '.dng'}
GUIDANCE = '''Product photos are available from the existing Dropbox tags, not from web search.
Only request photos when the customer asks to see products/examples/photos or accepts an offer to see them, or when the company guidance on new selections applies; use the conversation to resolve follow-ups. Do not send photos for unrelated questions, image-input tests, or a refusal.
Use all explicit product constraints from the request/context; never silently drop a requested model, make, material or color. At least one product tag is required. If the product is unclear, ask a concise question instead of searching.
Product tags: mats=коврики, bag=сумки, suitcase=чемоданы, suitbag=сумка для костюма, trunk=коврик в багажник, trunkbox=органайзер, luggage=комплект органайзеров, keycase=чехол на автоключ, keybox=кейс для ключей, watchcase, pillow, seatscape, wallet, notebook, statuette, shoehorn, beltplugs, nametag, pets, booster, seat=автокресло, shell=защита спинок, painting, helmet, iphonecase, backpack, other.
Bag models: lusso, corsa, corsamini, corsapro, martello, diamante, elegantemini, elegante, monte, laptop, business, cosmetic, shoebag. Mats: 2d, 3d.
Materials: leather (ambiguous natural/eco metadata; never claim composition from this tag), alcantara, wool, velour, carbon, exotic. Mats and trunk mats are not made from natural or exotic leather: never combine exotic with mats or trunk. Keycases and other products keep their usual materials, including exotic leather. Colors: red, black, blue (all blue shades), purple, yellow, white, grey (not gray), green, orange, brown, pink; these describe MAIN material colors, not stitching/lining/small accents.
Car makes/models use lowercase joined names: bmw, mercedes, audi, landrover, lamborghini, porsche, rollsroyce, bentley, x5, 7series, gls, gclass, landcruiser, etc. Some real model tags contain an underscore instead of a space, e.g. range_rover. custom means no car branding, not any custom order. Optional content preference: studio, life, prof.
Photo purposes: introduction = first broad mats consultation with a known vehicle; selection = relevant mats examples after coverage/material/color preferences are known; requested = other explicit photo requests. For introduction pass mats plus the known car make/model tags only: code prepares two mats, one trunk, one bag and one carbon keycase, preserving the vehicle on every search. For selection pass mats, the chosen 2d/3d, material and all selected car/color constraints: code prepares at most three distinct products. Never use introduction for a bag-only inquiry, already shown introduction, refusal, or unrelated conversation. Do not mix mutually exclusive products into one AND query.
Tags are exact AND filters, without #. Do not invent a year tag or treat a car make/model tag as fitment confirmation. If the request depends on unrepresented details (exact shade, stitching, dimensions, year fitment, natural versus eco-leather), clarify or explicitly say they need confirmation; tagged examples are not verified exact matches for these details.
Only real finished Esteem product photos are sent: AI renders, before pictures, China products and design projects are excluded. One tagged hero image per unique product is the intended selection. Never assume every photo in a folder shows the same product.
Tags are company metadata, not independent visual verification. A black tag does not mean solid black or no other colors; present tagged examples without claiming an exact shade, all-black design, or unseen details.
'''


class PhotoError(RuntimeError):
    pass


def clean_tags(tags):
    if not isinstance(tags, list) or not 1 <= len(tags) <= 12:
        raise PhotoError('Supply 1–12 exact tags')
    if any(not isinstance(t, str) or not re.fullmatch('[a-z0-9_]{1,40}', t) for t in tags):
        raise PhotoError('Invalid tag')
    tags = list(dict.fromkeys(tags))
    if not PRODUCTS.intersection(tags) or EXCLUDED.intersection(tags):
        raise PhotoError('A supported finished-product tag is required')
    if MAT_PRODUCTS.intersection(tags) and MAT_FORBIDDEN.intersection(tags):
        raise PhotoError('Mats are not made from natural or exotic leather')
    return tags


def forbidden_material(path, tags):
    """Excluded content for every product; natural/exotic leather only for mats and trunk mats."""
    if EXCLUDED.intersection(tags): return True
    return bool(MAT_PRODUCTS.intersection(tags) and (MAT_FORBIDDEN.intersection(tags) or re.search(
        r'натуральн|крокодил|питон|genuine[ _-]*leather|natural[ _-]*leather|crocodile|python[ _-]*leather',
        path, re.I)))


def in_root(path):
    return isinstance(path, str) and path.lower().startswith(ROOT.lower() + '/')


class DropboxPhotos:
    def __init__(self, state=None, opener=urlopen):
        state = state or STATE
        self.state, self.opener = Path(state), opener
        self.cache = self.state/'photo-cache'
        self._index = None

    def index(self):
        """Tagged files from the local index, or None when it is missing or too old."""
        if self._index is None:
            try:
                data = json.loads((self.state/INDEX_NAME).read_text())
                fresh = data['root'] == ROOT and time.time() - data['built_at'] < INDEX_MAX_AGE
                self._index = data['files'] if fresh else False
            except (OSError, ValueError, KeyError):
                self._index = False
        return self._index or None

    def token(self):
        with (self.state/'dropbox-token.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.state/'dropbox-token.json'
            token = json.loads(path.read_text())
            if token.get('root_path') != ROOT:
                raise PhotoError('Unexpected Dropbox root')
            if token.get('expires_at', 0) < time.time() + 120:
                req = Request('https://api.dropboxapi.com/oauth2/token', data=urlencode({
                    'grant_type':'refresh_token', 'client_id':token['client_id'],
                    'refresh_token':token['refresh_token']}).encode(),
                    headers={'Content-Type':'application/x-www-form-urlencoded'})
                try:
                    with self.opener(req, timeout=30) as r: fresh = json.load(r)
                except Exception:
                    raise PhotoError('Dropbox authorization unavailable') from None
                token.update(fresh)
                token['expires_at'] = time.time() + fresh['expires_in']
                tmp = path.with_suffix('.tmp')
                tmp.write_text(json.dumps(token)); tmp.chmod(0o600); tmp.replace(path)
            return token['access_token']

    def rpc(self, route, payload):
        if route not in {'files/search_v2','files/search/continue_v2','files/tags/get','files/get_metadata',
                         'files/list_folder','files/list_folder/continue'}:
            raise PhotoError('Unsupported Dropbox operation')
        req = Request('https://api.dropboxapi.com/2/'+route, data=json.dumps(payload).encode(),
                      headers={'Authorization':'Bearer '+self.token(), 'Content-Type':'application/json'})
        try:
            with self.opener(req, timeout=35) as r: return json.load(r)
        except Exception:
            raise PhotoError('Dropbox search unavailable') from None

    def tags_for(self, files):
        paths = [f['path_display'] for f in files if in_root(f.get('path_display'))]
        if not paths: return {}
        data = self.rpc('files/tags/get', {'paths':paths})
        return {row['path'].lower():{x['tag_text'] for x in row.get('tags',[]) if x.get('.tag')=='user_generated_tag'}
                for row in data['paths_to_tags']}

    def search(self, tags, count=3, exclude_ids=(), *, extensions=IMAGE_EXTENSIONS, distinct_products=False, exclude_folders=()):
        tags = clean_tags(tags)
        if type(count) is not int or not 1 <= count <= 5: raise PhotoError('Select 1–5 photos')
        excluded = set(exclude_ids)
        wanted = set(tags)
        def eligible(m):
            return (m.get('.tag') == 'file' and in_root(m.get('path_display'))
                    and Path(m.get('name','')).suffix.lower() in extensions
                    and m.get('id') not in excluded and m.get('is_downloadable',True)
                    and (m.get('size',0) <= MAX_PHOTO_BYTES or Path(m['name']).suffix.lower() not in IMAGE_EXTENSIONS)
                    and str(Path(m['path_display']).parent) not in exclude_folders)
        index = self.index()
        if index is None:
            found = self.live_matches(tags, count, eligible, distinct_products)
        else:
            found = [m for m in index if wanted.issubset(m['tags']) and eligible(m)
                     and not forbidden_material(m['path_display'], set(m['tags']))]
        found.sort(key=lambda m: ('studio' not in m['tags'], 'prof' not in m['tags'], m['path_display']))
        # Prefer distinct product folders rather than multiple angles of the same example.
        selected, folders = [], set()
        for m in found:
            folder = str(Path(m['path_display']).parent)
            if folder not in folders:
                selected.append(m); folders.add(folder)
            if len(selected) == count: break
        # If fewer distinct folders exist, fill the batch with other tagged photos.
        selected_ids={m['id'] for m in selected}
        for m in found:
            if len(selected)==count: break
            if not distinct_products and m['id'] not in selected_ids:
                selected.append(m);selected_ids.add(m['id'])
        return selected

    def live_matches(self, tags, count, eligible, distinct_products):
        """Page through Dropbox search. Slow: used only without a fresh local index."""
        # Search one selective tag, then verify every required tag. Dropbox multi-tag search can be OR.
        primary = next((t for t in tags if t in MODELS), None)
        primary = primary or next((t for t in tags if t not in PRODUCTS|MATERIALS|COLORS|{'studio','life','prof'}), tags[0])
        data = self.rpc('files/search_v2', {'query':'#'+primary, 'options':{'path':ROOT,'max_results':100}})
        seen, found, pages = set(), [], 0
        while True:
            pages += 1
            files = []
            for match in data.get('matches',[]):
                m = match.get('metadata',{}); m = m.get('metadata',m)
                if m.get('id') not in seen and eligible(m):
                    seen.add(m['id']); files.append(m)
            actual = self.tags_for(files)
            for m in files:
                present = actual.get(m['path_display'].lower(),set())
                if set(tags).issubset(present) and not forbidden_material(m['path_display'], present):
                    found.append({**m,'tags':sorted(present)})
            enough = (len({str(Path(m['path_display']).parent) for m in found}) if distinct_products else len(found)) >= count
            if enough or not data.get('has_more'): break
            if pages >= 10:
                raise PhotoError('Photo search limit reached before completing selection')
            data = self.rpc('files/search/continue_v2', {'cursor':data['cursor']})
        return found

    def content(self, route, payload):
        req = Request('https://content.dropboxapi.com/2/'+route, data=b'', headers={
            'Authorization':'Bearer '+self.token(), 'Dropbox-API-Arg':json.dumps(payload,ensure_ascii=True)})
        try:
            with self.opener(req, timeout=60) as r: data = r.read(MAX_PHOTO_BYTES+1)
        except Exception:
            raise PhotoError('Photo download unavailable') from None
        if not 0 < len(data) <= MAX_PHOTO_BYTES: raise PhotoError('Photo exceeds delivery size limit')
        return data

    def download(self, asset, required_tags):
        fresh = self.rpc('files/get_metadata', {'path':asset['id']})
        if fresh.get('.tag') != 'file' or not in_root(fresh.get('path_display')):
            raise PhotoError('Photo is outside the authorized library')
        tags = self.tags_for([fresh]).get(fresh['path_display'].lower(),set())
        if not set(required_tags).issubset(tags) or forbidden_material(fresh['path_display'], tags):
            raise PhotoError('Photo tags changed')
        key = hashlib.sha256((fresh['id']+fresh.get('rev','')+'photo-v1').encode()).hexdigest()
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.state/'photo-cache.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for suffix in ('.jpg','.png'):
                dest = self.cache/(key+suffix)
                if dest.is_file():
                    os.utime(dest,None)
                    return str(dest)
            try:
                data = self.content('files/get_thumbnail_v2', {'resource':{'.tag':'path','path':fresh['id']},
                    'format':'jpeg','size':'w1024h768','mode':'fitone_bestfit'})
            except PhotoError:
                if Path(fresh['name']).suffix.lower() not in {'.jpg','.jpeg','.png'} or fresh.get('size',0)>8*1024*1024:
                    raise
                data = self.content('files/download', {'path':fresh['id']})
            suffix = '.jpg' if data.startswith(b'\xff\xd8\xff') else '.png' if data.startswith(b'\x89PNG\r\n\x1a\n') else None
            if suffix is None: raise PhotoError('Dropbox did not return a supported image')
            existing = list(self.cache.glob('*'))
            total = sum(p.stat().st_size for p in existing if p.is_file())
            for old in sorted(existing, key=lambda p:p.stat().st_mtime):
                if total+len(data) <= 512*1024*1024: break
                if old.is_file() and time.time()-old.stat().st_mtime>86400:
                    total-=old.stat().st_size; old.unlink()
            if total+len(data)>512*1024*1024: raise PhotoError('Photo cache capacity reached')
            dest=self.cache/(key+suffix);tmp=dest.with_suffix('.tmp')
            tmp.write_bytes(data);tmp.chmod(0o600);tmp.replace(dest)
            return str(dest)

    def prepare(self, tags, count=3, exclude_ids=(), *, distinct_products=False, folders=None):
        tags=clean_tags(tags)
        excluded=set(exclude_ids);ready=[];attempts=0;failed=False
        folders=set() if folders is None else folders
        if type(count) is not int or not 1<=count<=5: raise PhotoError('Select 1–5 photos')
        while len(ready)<count and attempts<count*3:
            options={'distinct_products':True,'exclude_folders':folders} if distinct_products else {}
            matches=self.search(tags,count-len(ready),exclude_ids=excluded,**options)
            if not matches: break
            for asset in matches:
                excluded.add(asset['id']);attempts+=1
                try:
                    path=self.download(asset,tags)
                    ready.append({'id':asset['id'],'path':path,'tags':asset['tags']})
                    if distinct_products: folders.add(str(Path(asset['path_display']).parent))
                except PhotoError:
                    failed=True
        if not ready and failed: raise PhotoError('Matching photos could not be downloaded')
        return ready


def prepare_request(library, tags, purpose='requested', count=3, exclude_ids=()):
    """Execute a typed selection; never broaden a customer's constraints to fill a batch."""
    tags = clean_tags(tags)
    if purpose not in ('introduction', 'selection', 'requested'):
        raise PhotoError('Invalid photo purpose')
    if type(count) is not int or not 1 <= count <= 5:
        raise PhotoError('Select 1–5 photos')
    if purpose == 'introduction':
        vehicle = [t for t in tags if t not in PRODUCTS | MODELS | MATERIALS | COLORS | {'studio','life','prof','custom'}]
        if 'mats' not in tags or not vehicle or set(tags) != {'mats', *vehicle}:
            raise PhotoError('Introduction requires mats and only known vehicle tags')
        return introduction(library, vehicle, exclude_ids)
    elif purpose == 'selection':
        if PRODUCTS.intersection(tags)!={'mats'} or len({'2d','3d'}.intersection(tags))!=1 or not MATERIALS.intersection(tags):
            raise PhotoError('Selection requires mats, coverage and material')
        queries = [(tags, min(count, 3), [])]
    else:
        queries = [(tags, count, [])]
    ready, missing, unavailable = [], [], []
    excluded = set(exclude_ids)
    options = {'distinct_products':True} if purpose != 'requested' else {}
    for query, limit, fallbacks in queries:
        try:
            photos = library.prepare(query, limit, exclude_ids=sorted(excluded), **options)
        except PhotoError:
            unavailable.append(query)
            continue
        ready.extend(photos)
        excluded.update(p['id'] for p in photos)
        if len(photos) < limit:
            missing.append({'tags':query,'requested':limit,'prepared':len(photos)})
    exhausted=False
    if purpose=='selection' and not ready and not unavailable and excluded:
        try:
            exhausted=bool(library.search(tags,1))
        except PhotoError:
            unavailable.append(tags)
    return {'photos':ready, 'purpose':purpose, 'missing':missing, 'unavailable':unavailable,
            'exhausted':exhausted,
            'needs_mockup':purpose == 'selection' and not ready and not unavailable and not exhausted}


MAKES = set(('bmw mercedes audi landrover lamborghini porsche rollsroyce bentley ferrari mclaren zeekr toyota lexus '
              'volkswagen tesla cadillac genesis maserati astonmartin jaguar volvo infiniti nissan hyundai kia lixiang '
              'chevrolet ford jeep dodge mini skoda haval geely chery tank hongqi exeed voyah maybach').split())
NOT_VEHICLE = PRODUCTS | MODELS | MATERIALS | COLORS | EXCLUDED | MAT_FORBIDDEN | {'studio', 'life', 'prof', 'custom', 'van'}


def introduction(library, vehicle, exclude_ids=()):
    """Intro gallery: 2 mats, 1 trunk, 1 bag, 1 carbon keycase. For each category search the exact model;
    if there are not enough photos, models tagged together with it in Dropbox (x5 photos also carry x6, x7),
    most frequent first; then the make alone. Photos of one category come from different product folders."""
    make = next((t for t in vehicle if t in MAKES), vehicle[0])
    models = [t for t in vehicle if t != make]
    categories = [(['mats'], 2), (['trunk'], 1), (['bag'], 1), (['keycase', 'carbon'], 1)]
    ready, missing, unavailable, substitutions = [], [], [], []
    excluded = set(exclude_ids)

    def nearest(got):
        counts = {}
        for photo in ready + got:
            if not set(models) <= set(photo['tags']): continue
            for tag in photo['tags']:
                if tag not in NOT_VEHICLE and tag not in vehicle:
                    counts[tag] = counts.get(tag, 0) + 1
        return sorted(counts, key=lambda t: -counts[t])

    for base, limit in categories:
        exact = base + vehicle
        got, failed, folders = [], False, set()  # distinct products within a category
        steps = [exact]
        if models:
            steps += [None]  # placeholder: nearest models are known only after earlier results
            steps += [base + [make]]
        for step in steps:
            if len(got) >= limit: break
            queries = [base + [make, t] for t in nearest(got)] if step is None else [step]
            for query in queries:
                if len(got) >= limit: break
                try:
                    photos = library.prepare(query, limit - len(got), exclude_ids=sorted(excluded),
                                             distinct_products=True, folders=folders)
                except PhotoError:
                    failed = True
                    continue
                if photos and query != exact:
                    substitutions.append({'requested': exact, 'used': query, 'photos': len(photos)})
                got += photos
                excluded.update(p['id'] for p in photos)
        ready += got
        if failed and not got: unavailable.append(exact)
        elif len(got) < limit: missing.append({'tags': exact, 'requested': limit, 'prepared': len(got)})
    return {'photos': ready, 'purpose': 'introduction', 'missing': missing, 'unavailable': unavailable,
            'substitutions': substitutions, 'exhausted': False, 'needs_mockup': False}


def pack_reply(text, photos, search_tags=None, visual_notes=None):
    if not photos: return text
    if len(text)>1000: text=text[:997]+'…'
    data={'text':text,'photos':photos}
    if visual_notes is not None: data['visual_notes']=visual_notes
    if search_tags is not None: data['search_tags']=clean_tags(search_tags)
    return PREFIX+json.dumps(data,ensure_ascii=False)


def unpack_reply(reply, state=None):
    state = state or STATE
    if not isinstance(reply,str) or not reply.startswith(PREFIX): return reply, []
    data=json.loads(reply[len(PREFIX):])
    if not isinstance(data.get('text'),str) or not isinstance(data.get('photos'),list) or not 1<=len(data['photos'])<=5:
        raise PhotoError('Invalid prepared photo reply')
    photos=data['photos']
    for photo in photos:
        path=Path(photo['path'])
        if path.parent.resolve() != (Path(state)/'photo-cache').resolve() or not re.fullmatch(r'[a-f0-9]{64}\.(jpg|png)',path.name):
            raise PhotoError('Invalid prepared photo path')
        if not path.is_file(): raise PhotoError('Prepared photo no longer available')
    return data['text'],photos


def history_text(reply):
    if not isinstance(reply,str) or not reply.startswith(PREFIX): return reply
    data=json.loads(reply[len(PREFIX):])
    notes=data.get('visual_notes','')
    numbered='; '.join('Photo '+str(i+1)+': '+', '.join(p['tags']) for i,p in enumerate(data['photos']))
    return data['text']+'\n[Product photos attached: '+numbered+']'+('\n[Visual inspection notes: '+notes+']' if notes else '')


def selection_context(replies):
    """Recover per-chat selections from durable jobs, independently of summaries/cache."""
    excluded=set();last_tags=[]
    for reply in replies:
        if not isinstance(reply,str) or not reply.startswith(PREFIX): continue
        data=json.loads(reply[len(PREFIX):])
        excluded.update(p['id'] for p in data['photos'] if isinstance(p.get('id'),str))
        if data.get('search_tags'): last_tags=clean_tags(data['search_tags'])
    return {'exclude_ids':sorted(excluded),'last_search_tags':last_tags}


def lead_opening_context(channel, chat, database=None):
    """Read only this runtime-verified recipient's confirmed form lead, without paths or credentials."""
    phone=str(chat).split('@')[0].lstrip('+')
    if not phone.isdigit() or str(chat).endswith('@lid'): return None
    path=Path(database or Path(__file__).resolve().parents[1]/'test-form/submissions.sqlite3')
    if not path.is_file(): return None
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            for payload,opening in db.execute(
                "SELECT payload,opening FROM jobs WHERE channel=? AND status='sent' ORDER BY created DESC",(channel,)):
                lead=json.loads(payload)
                if lead.get('phone','').lstrip('+')==phone:
                    return {'customer_lead':{'name':lead.get('name'),'inquiry':lead.get('inquiry')},
                            'confirmed_opening':history_text(opening)}
    except sqlite3.Error:
        return None
    return None


def inspect_prepared_photos(photos):
    import importlib.util
    root=Path(__file__).resolve().parents[1]
    spec=importlib.util.spec_from_file_location('esteem_outgoing_vision',root/'telegram-chip/agent/bridge.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    config=json.loads((root/'telegram-chip/agent/config.json').read_text())
    return module.CodexChat(config).inspect_outgoing(photos,text='Подбери короткую подпись к этим примерам изделий.')
