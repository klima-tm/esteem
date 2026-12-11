import json,sys
from pathlib import Path
from urllib.error import HTTPError,URLError
ROOT=Path('/root/projects/esteem')
sys.path.insert(0,str(ROOT/'control'))
import server
server.TOKEN=(ROOT/'control/token').read_text().strip()
from errors import Offline,Unavailable,Uncertain

def resolve_whatsapp(phone):
    # This lookup never sends, so a bridge that is definitely down can be skipped.
    # Timeouts and other lookup errors still stop for review.
    try:return server.call('http://127.0.0.1:3011/funnel/resolve',{'phone':phone},timeout=30)
    except HTTPError as exc:
        if exc.code==503:raise Offline('WhatsApp is not connected') from exc
        raise
    except URLError as exc:
        if isinstance(exc.reason,ConnectionError):raise Offline('WhatsApp bridge is not running') from exc
        raise
    except ConnectionError as exc:
        raise Offline('WhatsApp bridge stopped during lookup') from exc

def attempt(channel,phone,text,key):
    if channel=='telegram':
        r=server.call('http://127.0.0.1:8080/funnel/contact',{'phone':phone,'message':text,'request_id':key},timeout=100)
        if r['status']=='unavailable':raise Unavailable(r.get('reason','Telegram unavailable'))
        if r['status']!='sent':raise Uncertain(r.get('reason','Telegram send uncertain'))
        return str(r['message_id'])
    if channel=='whatsapp':
        r=resolve_whatsapp(phone)
        if r.get('exists') is False:raise Unavailable('Phone not registered on WhatsApp')
        if r.get('exists') is not True:raise Uncertain('WhatsApp lookup uncertain')
    if channel=='max':
        r=server.call('http://127.0.0.1:3012/resolve',{'phone':phone},server.TOKEN,timeout=30)
        if r.get('exists') is False:raise Unavailable('Phone not registered on MAX')
        if r.get('exists') is not True:raise Uncertain('MAX lookup uncertain')
    try:return str(server.send({'channel':channel,'phone':phone,'message':text},key))
    except server.NotConnected as exc:raise Offline(str(exc)) from exc
