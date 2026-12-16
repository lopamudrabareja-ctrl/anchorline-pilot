/**
 * Anchorline email relay. Paste into script.google.com while signed in to the BOT's Gmail account.
 * It lets the trading system send and read that Gmail over HTTPS (Railway's Hobby plan blocks SMTP).
 *
 * 1. Set SECRET below to a long random string, and put the same string in Railway as EMAIL_RELAY_SECRET.
 * 2. Deploy -> New deployment -> type "Web app" -> Execute as: Me -> Who has access: Anyone -> Deploy.
 * 3. Approve the Gmail permissions (Advanced -> Go to project -> Allow).
 * 4. Copy the Web app URL (ends in /exec) into Railway as EMAIL_RELAY_URL.
 */
const SECRET = 'CHANGE_ME_TO_A_LONG_RANDOM_STRING';

function doPost(e) {
  let req;
  try { req = JSON.parse(e.postData.contents); } catch (err) { return out({ ok: false, error: 'bad json' }); }
  if (req.secret !== SECRET) return out({ ok: false, error: 'bad secret' });

  if (req.action === 'ping') {
    return out({ ok: true, account: Session.getActiveUser().getEmail() });
  }

  if (req.action === 'send') {
    const opts = { name: 'Anchorline Pilot' };
    if (req.html) opts.htmlBody = req.html;
    GmailApp.sendEmail(req.to, req.subject, req.text, opts);
    return out({ ok: true });
  }

  if (req.action === 'reply') {
    const m = GmailApp.getMessageById(req.gmail_id);
    m.reply(req.text);
    return out({ ok: true });
  }

  if (req.action === 'fetch') {
    const threads = GmailApp.search('in:inbox is:unread', 0, 25);
    const messages = [];
    threads.forEach(function (t) {
      t.getMessages().forEach(function (m) {
        if (!m.isUnread()) return;
        messages.push({
          id: m.getHeader('Message-ID') || m.getId(),
          gmail_id: m.getId(),
          from: m.getFrom(),
          subject: m.getSubject(),
          date: m.getDate().toISOString(),
          body: m.getPlainBody(),
          auth: m.getHeader('Authentication-Results') || ''
        });
      });
    });
    return out({ ok: true, ack: true, messages: messages });
  }

  // Called once the trading system has stored the messages, so a lost reply can never lose an email.
  if (req.action === 'mark_read') {
    (req.gmail_ids || []).forEach(function (id) { GmailApp.getMessageById(id).markRead(); });
    return out({ ok: true });
  }

  return out({ ok: false, error: 'unknown action' });
}

function out(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
