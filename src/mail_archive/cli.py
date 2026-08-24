import argparse, hashlib, json, logging, mailbox, os, re, sys
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
import psycopg
from .parser import parse_message
LOG=logging.getLogger('mail_archive')

def initialize(conn):
    conn.execute(files('mail_archive').joinpath('sql/schema.sql').read_text()); conn.commit()
def begin_source(conn,path):
    st=path.stat(); key=hashlib.sha256(f'{path.resolve()}\0{st.st_size}\0{st.st_mtime_ns}'.encode()).hexdigest()
    row=conn.execute('select id,completed_at is not null and errors=0 from import_sources where source_key=%s',(key,)).fetchone()
    if row and row[1]: return row[0],True
    if row:
        sid=row[0]; conn.execute('delete from message_imports where source_id=%s',(sid,)); conn.execute('delete from import_errors where source_id=%s',(sid,))
        conn.execute('update import_sources set started_at=now(),completed_at=null,messages_seen=0,messages_inserted=0,errors=0 where id=%s',(sid,))
    else:
        sid=conn.execute('insert into import_sources(source_key,path,size_bytes,modified_at) values(%s,%s,%s,%s) returning id',(key,str(path.resolve()),st.st_size,datetime.fromtimestamp(st.st_mtime,timezone.utc))).fetchone()[0]
    conn.commit(); return sid,False
def save(conn,sid,seq,m):
    thread=conn.execute("""insert into threads(external_thread_id,normalized_subject,first_message_at,last_message_at) values(%s,%s,%s,%s)
      on conflict(external_thread_id) do update set first_message_at=least(threads.first_message_at,excluded.first_message_at),last_message_at=greatest(threads.last_message_at,excluded.last_message_at) returning id""",(m.thread_key,m.normalized_subject,m.sent_at,m.sent_at)).fetchone()[0]
    row=conn.execute('select id from messages where content_hash=%s or message_id=%s limit 1',(m.digest,m.message_id)).fetchone(); inserted=False
    if row: mid=row[0]
    else:
        mid=conn.execute("""insert into messages(message_id,content_hash,thread_id,parent_message_id,sent_at,subject,normalized_subject,body_text,body_html,snippet,headers,raw_message,raw_size_bytes,has_attachments,is_draft)
          values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s) returning id""",(m.message_id,m.digest,thread,m.parent_id,m.sent_at,m.subject,m.normalized_subject,m.text,m.html,re.sub(r'\s+',' ',m.text)[:500],json.dumps(m.headers),m.raw,len(m.raw),bool(m.attachments),any(x.lower()=='draft' for x in m.labels))).fetchone()[0]; inserted=True
        for role,addr,name,pos in m.addresses:
            found=conn.execute('select id from email_addresses where normalized_address=lower(%s)',(addr,)).fetchone()
            if found: aid=found[0]; conn.execute('update email_addresses set first_seen_at=least(first_seen_at,%s),last_seen_at=greatest(last_seen_at,%s) where id=%s',(m.sent_at,m.sent_at,aid))
            else:
                cid=conn.execute('insert into contacts(display_name) values(%s) returning id',(name,)).fetchone()[0]
                aid=conn.execute('insert into email_addresses(address,contact_id,first_seen_at,last_seen_at) values(%s,%s,%s,%s) returning id',(addr,cid,m.sent_at,m.sent_at)).fetchone()[0]
            conn.execute('insert into message_addresses(message_id,address_id,role,display_name,position) values(%s,%s,%s,%s,%s) on conflict do nothing',(mid,aid,role,name,pos))
        for path,name,ctype,disp,cid,data,text in m.attachments:
            conn.execute("""insert into attachments(message_id,part_path,filename,content_type,content_disposition,content_id,size_bytes,sha256,content,extracted_text)
             values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",(mid,path,name,ctype,disp,cid,len(data),hashlib.sha256(data).hexdigest(),data,text))
        for label in m.labels: conn.execute('insert into message_labels values(%s,%s) on conflict do nothing',(mid,label))
    conn.execute('insert into message_imports(source_id,source_sequence,message_id) values(%s,%s,%s)',(sid,seq,mid)); return inserted
def ingest(conn,path,batch):
    sid,done=begin_source(conn,path)
    if done: LOG.info('unchanged; skipping %s',path); return
    seen=added=errors=0; box=mailbox.mbox(path,create=False)
    try:
        for seq,key in enumerate(box.iterkeys()):
            seen+=1
            try:
                with conn.transaction(): added+=save(conn,sid,seq,parse_message(box.get_bytes(key,from_=False)))
            except Exception as exc:
                errors+=1; conn.execute('insert into import_errors(source_id,source_sequence,error_type,error_message) values(%s,%s,%s,%s)',(sid,seq,type(exc).__name__,str(exc)[:4000])); LOG.warning('%s message %s: %s',path,seq,exc)
            if seen%batch==0:
                conn.execute('update import_sources set messages_seen=%s,messages_inserted=%s,errors=%s where id=%s',(seen,added,errors,sid)); conn.commit()
        conn.execute('update import_sources set messages_seen=%s,messages_inserted=%s,errors=%s,completed_at=now() where id=%s',(seen,added,errors,sid)); conn.commit()
    finally: box.close()
    LOG.info('%s: %d seen, %d new, %d errors',path,seen,added,errors)
def main(argv=None):
    p=argparse.ArgumentParser(description='PostgreSQL mbox archive importer'); p.add_argument('--dsn',default=os.getenv('MAIL_ARCHIVE_DSN')); p.add_argument('-v','--verbose',action='store_true')
    sub=p.add_subparsers(dest='command',required=True); sub.add_parser('init'); sub.add_parser('mcp'); ing=sub.add_parser('ingest'); ing.add_argument('mbox',nargs='+',type=Path); ing.add_argument('--batch-size',type=int,default=250)
    pi=sub.add_parser('ingest-public-inbox',help='incrementally ingest public-inbox v1 Git repositories'); pi.add_argument('repository',nargs='+',type=Path); pi.add_argument('--ref',default='master'); pi.add_argument('--batch-size',type=int,default=250)
    args=p.parse_args(argv); logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,format='%(levelname)s %(message)s')
    if not args.dsn: p.error('set MAIL_ARCHIVE_DSN or pass --dsn')
    try:
        if args.command=='mcp':
            from .mcp_server import run
            run(args.dsn); return 0
        with psycopg.connect(args.dsn) as conn:
            if args.command=='init': initialize(conn)
            elif args.command=='ingest':
                for path in args.mbox:
                    if not path.is_file(): raise FileNotFoundError(path)
                    ingest(conn,path,args.batch_size)
            else:
                from .public_inbox import ingest as ingest_public_inbox
                for repository in args.repository:
                    ingest_public_inbox(conn,repository,args.ref,args.batch_size,save)
    except Exception as exc: LOG.error('%s',exc); return 1
    return 0
if __name__=='__main__': sys.exit(main())
