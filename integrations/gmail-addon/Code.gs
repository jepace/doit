/**
 * doit — Gmail side panel (Google Workspace add-on, Apps Script).
 *
 * Shows today's + overdue tasks (tap ✓ to complete), a quick-add box, and —
 * while an email is open — "Make this email a task" (subject as the task,
 * sender + a link back to the email in the note; the email body is never
 * sent anywhere).
 *
 * Talks to doit's REST API (/api/v1) with an AI Agents token (read + write)
 * that you paste into the panel once. The token is kept in this script's
 * per-user properties — private to your Google account.
 *
 * Setup: see README.md next to this file.
 */

// Your doit server. Must also be listed under "urlFetchWhitelist" in appsscript.json.
var DOIT_URL = 'https://doit.pacehouse.com';

// ── Triggers ────────────────────────────────────────────────

function onHomepage(e) {
  return hasToken() ? buildHomeCard() : buildSettingsCard();
}

function onGmailMessage(e) {
  if (!hasToken()) return buildSettingsCard();
  return [buildEmailCard(e), buildHomeCard()];
}

function onSettings(e) {
  return CardService.newUniversalActionResponseBuilder()
    .displayAddOnCards([buildSettingsCard()]).build();
}

// ── Cards ───────────────────────────────────────────────────

function buildHomeCard(flash) {
  var today = todayIso();
  var card = CardService.newCardBuilder()
    .setHeader(CardService.newCardHeader().setTitle('doit').setSubtitle('Due today & overdue'));

  var list = CardService.newCardSection();
  var tasks;
  try {
    tasks = api('get', '/api/v1/tasks?status=open&due_before=' + today + '&limit=40').tasks;
  } catch (err) {
    list.addWidget(CardService.newTextParagraph().setText('⚠️ ' + esc(err.message)));
    tasks = null;
  }
  if (tasks && !tasks.length) {
    list.addWidget(CardService.newTextParagraph().setText('Nothing due today. 🎉'));
  }
  (tasks || []).forEach(function (t) {
    var overdue = t.due && t.due < today;
    var label = [overdue ? 'Overdue · ' + t.due : 'Today', t.context, t.who ? '@' + t.who : '']
      .filter(String).join('  ·  ');
    list.addWidget(CardService.newDecoratedText()
      .setText(esc(t.description))
      .setBottomLabel(label)
      .setWrapText(true)
      .setButton(CardService.newTextButton()
        .setText('✓')
        .setOnClickAction(CardService.newAction()
          .setFunctionName('onComplete')
          .setParameters({ id: t.id, desc: t.description.slice(0, 80) }))));
  });
  card.addSection(list);
  card.addSection(addSection('Quick add', '', 'onQuickAdd'));
  card.setFixedFooter(CardService.newFixedFooter().setPrimaryButton(
    CardService.newTextButton().setText('Open doit').setOpenLink(CardService.newOpenLink().setUrl(DOIT_URL + '/'))));
  return card.build();
}

function buildEmailCard(e) {
  var info = currentMessage(e);
  var card = CardService.newCardBuilder()
    .setHeader(CardService.newCardHeader().setTitle('Make this email a task'));
  var section = addSection(null, cleanDescription(info.subject || 'Follow up on email'), 'onAddFromEmail');
  section.addWidget(CardService.newTextParagraph()
    .setText('<font color="#80868b">The note will link back to this email' +
             (info.from ? ' from ' + esc(info.from) : '') + '.</font>'));
  card.addSection(section);
  return card.build();
}

// A text box + due-date choice + Add button.
function addSection(title, prefill, handler) {
  var s = CardService.newCardSection();
  if (title) s.setHeader(title);
  s.addWidget(CardService.newTextInput().setFieldName('description').setTitle('Task').setValue(prefill || ''));
  s.addWidget(CardService.newSelectionInput()
    .setType(CardService.SelectionInputType.DROPDOWN)
    .setTitle('Due').setFieldName('due')
    .addItem('Today', 'today', true)
    .addItem('Tomorrow', 'tomorrow', false)
    .addItem('Next week', 'nextweek', false)
    .addItem('No date', 'none', false));
  s.addWidget(CardService.newTextButton().setText('Add task')
    .setTextButtonStyle(CardService.TextButtonStyle.FILLED)
    .setOnClickAction(CardService.newAction().setFunctionName(handler)));
  return s;
}

function buildSettingsCard() {
  var s = CardService.newCardSection()
    .addWidget(CardService.newTextParagraph().setText(
      'Connect your doit list. In doit, open <b>Settings → AI Agents</b>, create a token with ' +
      '<b>read</b> and <b>write</b> ticked, and paste it here. It is stored privately in your Google account.'))
    .addWidget(CardService.newTextInput().setFieldName('token').setTitle('doit token (doit_…)'))
    .addWidget(CardService.newTextButton().setText('Save')
      .setTextButtonStyle(CardService.TextButtonStyle.FILLED)
      .setOnClickAction(CardService.newAction().setFunctionName('onSaveToken')));
  if (hasToken()) {
    s.addWidget(CardService.newTextButton().setText('Disconnect')
      .setOnClickAction(CardService.newAction().setFunctionName('onForgetToken')));
  }
  return CardService.newCardBuilder()
    .setHeader(CardService.newCardHeader().setTitle('doit settings'))
    .addSection(s).build();
}

// ── Actions ─────────────────────────────────────────────────

function onComplete(e) {
  var p = e.parameters;
  try {
    var r = api('post', '/api/v1/tasks/' + encodeURIComponent(p.id) + '/complete', {});
    var msg = 'Done: ' + p.desc + (r.next_occurrence ? ' (next: ' + r.next_occurrence.due + ')' : '');
    return refresh(msg);
  } catch (err) {
    return notify('Could not complete: ' + err.message);
  }
}

function onQuickAdd(e) {
  return addTask(input(e, 'description'), input(e, 'due'), '');
}

function onAddFromEmail(e) {
  var info = currentMessage(e);
  var note = [
    info.from ? 'From: ' + info.from : '',
    info.subject ? 'Subject: ' + info.subject : '',
    info.link ? '[Open the email in Gmail](' + info.link + ')' : ''
  ].filter(String).join('\n');
  return addTask(input(e, 'description'), input(e, 'due'), note);
}

function addTask(desc, due, notes) {
  desc = cleanDescription(desc);
  if (!desc) return notify('Type a task first.');
  var body = { description: desc };
  var d = dueFor(due);
  if (d) body.due = d;
  if (notes) body.notes = notes;
  try {
    api('post', '/api/v1/tasks', body);
    return refresh('Added: ' + desc);
  } catch (err) {
    return notify('Could not add: ' + err.message);
  }
}

function onSaveToken(e) {
  var tok = (input(e, 'token') || '').replace(/\s+/g, '');   // strip pasted spaces / line breaks
  if (!/^doit_/.test(tok)) return notify('That doesn’t look like a doit token (it starts with doit_).');
  PropertiesService.getUserProperties().setProperty('DOIT_TOKEN', tok);
  try {
    api('get', '/api/v1/me');
  } catch (err) {
    PropertiesService.getUserProperties().deleteProperty('DOIT_TOKEN');
    return notify('doit rejected that token: ' + err.message);
  }
  return refresh('Connected to doit ✓');
}

function onForgetToken(e) {
  PropertiesService.getUserProperties().deleteProperty('DOIT_TOKEN');
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().updateCard(buildSettingsCard()))
    .setNotification(CardService.newNotification().setText('Disconnected.')).build();
}

// ── Helpers ─────────────────────────────────────────────────

function api(method, path, body) {
  var opts = {
    method: method,
    muteHttpExceptions: true,
    headers: { Authorization: 'Bearer ' + PropertiesService.getUserProperties().getProperty('DOIT_TOKEN') }
  };
  if (body !== undefined) { opts.contentType = 'application/json'; opts.payload = JSON.stringify(body); }
  var res = UrlFetchApp.fetch(DOIT_URL + path, opts);
  var code = res.getResponseCode(), data = {};
  try { data = JSON.parse(res.getContentText() || '{}'); } catch (x) { /* non-JSON (e.g. proxy page) */ }
  if (code >= 400) {
    var m = (data.error && data.error.message) || ('HTTP ' + code);
    if (code === 401) m = 'token not accepted — reconnect in “doit settings” (⋮ menu).';
    throw new Error(m);
  }
  return data;
}

function hasToken() {
  return !!PropertiesService.getUserProperties().getProperty('DOIT_TOKEN');
}

// Subject/sender of the open email, using only message metadata (no body).
function currentMessage(e) {
  var out = { subject: '', from: '', link: '' };
  var g = (e && e.gmail) || {};
  if (!g.messageId) return out;
  try {
    GmailApp.setCurrentMessageAccessToken(g.accessToken);
    var m = GmailApp.getMessageById(g.messageId);
    out.subject = m.getSubject() || '';
    out.from = m.getFrom() || '';
  } catch (err) { /* metadata unavailable — fall back to a generic task */ }
  if (g.threadId) out.link = 'https://mail.google.com/mail/u/0/#all/' + g.threadId;
  return out;
}

// doit descriptions are one line, ≤ 2000 chars, and can't contain #tags
// ("Invoice #4821" would read as a tag) — swap # for a look-alike.
function cleanDescription(s) {
  return String(s || '').replace(/[\r\n]+/g, ' ').replace(/#(?=\w)/g, '＃').trim().slice(0, 300);
}

function dueFor(choice) {
  if (choice === 'none') return '';
  var d = new Date();
  if (choice === 'tomorrow') d.setDate(d.getDate() + 1);
  if (choice === 'nextweek') d.setDate(d.getDate() + (((8 - d.getDay()) % 7) || 7));   // next Monday
  return Utilities.formatDate(d, Session.getScriptTimeZone(), 'yyyy-MM-dd');
}

function todayIso() {
  return Utilities.formatDate(new Date(), Session.getScriptTimeZone(), 'yyyy-MM-dd');
}

function input(e, name) {
  var f = e.commonEventObject && e.commonEventObject.formInputs && e.commonEventObject.formInputs[name];
  if (f && f.stringInputs && f.stringInputs.value) return f.stringInputs.value[0];
  return (e.formInput && e.formInput[name]) || '';
}

// Card text accepts a little HTML, so task text must be escaped.
function esc(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function notify(msg) {
  return CardService.newActionResponseBuilder()
    .setNotification(CardService.newNotification().setText(msg)).build();
}

function refresh(msg) {
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().updateCard(buildHomeCard()))
    .setNotification(CardService.newNotification().setText(msg)).build();
}
