from mail_archive.parser import normalize_subject, parse_message

def test_normalizes_replies():
    assert normalize_subject('Re: Fwd: [List] Dishwasher') == 'dishwasher'

def test_parses_html_addresses_labels_and_attachment():
    raw=(b'From: Alice Example <alice@example.com>\r\nTo: Bob <bob@example.net>\r\n'
         b'Date: Tue, 1 Aug 2023 12:00:00 -0700\r\nMessage-ID: <abc@example.com>\r\n'
         b'Subject: Receipt\r\nX-Gmail-Labels: Purchases,Important\r\n'
         b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=x\r\n\r\n'
         b'--x\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>Washing <b>machine</b></p>\r\n'
         b'--x\r\nContent-Type: text/plain\r\nContent-Disposition: attachment; filename="invoice.txt"\r\n\r\n$900\r\n--x--\r\n')
    m=parse_message(raw)
    assert m.message_id=='abc@example.com'
    assert 'Washing' in m.text and 'machine' in m.text
    assert m.attachments[0][1]=='invoice.txt'
    assert {a[1] for a in m.addresses}=={'alice@example.com','bob@example.net'}
    assert m.labels==['Important','Purchases']

def test_retains_message_with_malformed_address_header():
    raw=(b'From: Experian IdentityWorks <noreply@mail.experianidworks.com>\r\n'
         b'Reply-To: Experian IdentityWorks <noreply@[-MAILING_DOMAIN>\r\n'
         b'To: User <user@example.com>\r\n'
         b'Date: Wed, 1 Nov 2023 15:42:15 -0500 (CDT)\r\n'
         b'Message-ID: <malformed@example.com>\r\n'
         b'Subject: A malformed address header\r\n\r\nMessage body\r\n')
    m=parse_message(raw)
    assert m.message_id=='malformed@example.com'
    assert m.text=='Message body'
    assert m.headers['reply-to']=='Experian IdentityWorks <noreply@[-MAILING_DOMAIN>'
    assert ('reply_to','noreply@[-MAILING_DOMAIN','Experian IdentityWorks',0) in m.addresses
