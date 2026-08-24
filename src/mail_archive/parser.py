import hashlib, re, warnings
from dataclasses import dataclass
from datetime import timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

@dataclass
class Parsed:
    raw: bytes; digest: str; message_id: str|None; parent_id: str|None; thread_key: str; sent_at: object
    subject: str|None; normalized_subject: str; text: str; html: str|None; headers: dict; addresses: list; attachments: list; labels: list

def clean_text(v):
    return str(v).replace('\x00','') if v is not None else None
def clean_id(v):
    return (clean_text(v).strip().removeprefix('<').removesuffix('>') or None) if v else None
def normalize_subject(v):
    v=clean_text(v) or ''; old=None
    while old!=v: old,v=v,re.sub(r'^\s*(?:(?:re|fw|fwd)\s*:\s*|\[[^]]+\]\s*)','',v,flags=re.I)
    return re.sub(r'\s+',' ',v).strip().lower()
def parse_date(v):
    try:
        d=parsedate_to_datetime(v); return (d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d).astimezone(timezone.utc)
    except (TypeError,ValueError,OverflowError): return None
def get_header_values(msg,name):
    try:
        return [clean_text(value) for value in msg.get_all(name,[])]
    except Exception:
        # Headerregistry can itself fail while representing malformed address
        # headers. raw_items() avoids structured parsing and lets callers make
        # a best-effort interpretation without dropping the whole message.
        target=name.lower()
        return [clean_text(value) for key,value in msg.raw_items() if key.lower()==target]
def get_header(msg,name):
    values=get_header_values(msg,name)
    return values[0] if values else None
def get_address_values(values):
    addresses=[]
    for value in values:
        parsed=[pair for pair in getaddresses([value]) if clean_text(pair[1]).strip()]
        if not parsed:
            match=re.search(r'<([^<>]+)>',value)
            if match:
                name=value[:match.start()].strip().strip('"') or None
                parsed=[(name,match.group(1).strip())]
        addresses.extend(parsed)
    return addresses
def parse_message(raw):
    msg=BytesParser(policy=policy.default).parsebytes(raw); plain=[]; html=[]; attachments=[]
    def walk(part,path='0'):
        if part.is_multipart():
            for n,child in enumerate(part.iter_parts()): walk(child,path+'.'+str(n))
            return
        data=part.get_payload(decode=True)
        if data is None:
            value=part.get_payload(); data=value.encode('utf8','replace') if isinstance(value,str) else b''
        text=None
        if part.get_content_maintype()=='text':
            try: text=clean_text(data.decode(part.get_content_charset() or 'utf8','replace'))
            except LookupError: text=clean_text(data.decode('utf8','replace'))
        name=clean_text(part.get_filename()); disp=clean_text(part.get_content_disposition())
        if name or disp=='attachment': attachments.append((path,name,part.get_content_type(),disp,clean_id(part.get('content-id')),data,text))
        elif part.get_content_type()=='text/plain' and text: plain.append(text)
        elif part.get_content_type()=='text/html' and text: html.append(text)
    walk(msg); html_body='\n'.join(html) or None; body='\n'.join(plain).strip()
    if not body and html_body:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', XMLParsedAsHTMLWarning)
            body=BeautifulSoup(html_body,'html.parser').get_text('\n',strip=True)
    body=body.replace('\x00',''); addresses=[]
    for header in ('from','sender','reply-to','to','cc','bcc'):
        for pos,(name,addr) in enumerate(get_address_values(get_header_values(msg,header))):
            addr=clean_text(addr).strip(); name=clean_text(name).strip() or None
            if addr: addresses.append((header.replace('-','_'),addr,name,pos))
    headers={}
    for key in {x.lower() for x in msg.keys()}:
        vals=get_header_values(msg,key); headers[key]=vals[0] if len(vals)==1 else vals
    subject=get_header(msg,'subject'); norm=normalize_subject(subject)
    refs=re.findall(r'<([^>]+)>',get_header(msg,'references') or ''); gmail=(get_header(msg,'x-gm-thrid') or '').strip()
    thread='gmail:'+gmail if gmail else ('ref:'+refs[0] if refs else 'subject:'+hashlib.sha256(norm.encode()).hexdigest())
    labels=sorted({clean_text(x).strip() for x in ','.join(get_header_values(msg,'x-gmail-labels')).split(',') if clean_text(x).strip()})
    return Parsed(raw,hashlib.sha256(raw).hexdigest(),clean_id(get_header(msg,'message-id')),clean_id(get_header(msg,'in-reply-to')),thread,parse_date(get_header(msg,'date')),subject,norm,body,html_body,headers,addresses,attachments,labels)
