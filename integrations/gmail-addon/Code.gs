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
  // One card: the usual list, plus a button to turn this email into a task.
  // (Returning several cards makes Gmail show a bare list of card titles.)
  return buildHomeCard(e);
}

function onSettings(e) {
  return CardService.newUniversalActionResponseBuilder()
    .displayAddOnCards([buildSettingsCard()]).build();
}

// ── Cards ───────────────────────────────────────────────────

function buildHomeCard(e) {
  var today = todayIso();
  var card = CardService.newCardBuilder()
    .setHeader(CardService.newCardHeader().setTitle('Due today & overdue'));
  if (e && e.gmail && e.gmail.messageId) {     // an email is open
    card.addSection(CardService.newCardSection().addWidget(
      CardService.newTextButton().setText('＋ Make this email a task')
        .setTextButtonStyle(CardService.TextButtonStyle.FILLED)
        .setOnClickAction(CardService.newAction().setFunctionName('onEmailTask'))));
  }
  var tasks, more = false;
  try {
    var res = cachedList(today);
    tasks = res.tasks;
    more = res.truncated;   // the API caps the list; say "50+" rather than a wrong count
  } catch (err) {
    card.addSection(CardService.newCardSection()
      .addWidget(CardService.newTextParagraph().setText('⚠️ ' + esc(err.message))));
    tasks = null;
  }
  if (tasks) {
    var overdue = tasks.filter(function (t) { return t.due && t.due < today; });
    var dueToday = tasks.filter(function (t) { return t.due === today; });
    if (!tasks.length) {
      card.addSection(CardService.newCardSection()
        .addWidget(CardService.newTextParagraph().setText('Nothing due today. 🎉')));
    }
    // Overdue sorts first, so when the list is capped it's the overdue count that's short.
    if (overdue.length) card.addSection(taskSection('Overdue (' + overdue.length + (more ? '+' : '') + ')', overdue, today));
    if (more) card.addSection(CardService.newCardSection().addWidget(CardService.newTextParagraph()
      .setText('<font color="#80868b">Showing the first 50 — open DoIt for the rest.</font>')));
    if (dueToday.length) card.addSection(taskSection('Today (' + dueToday.length + ')', dueToday, today));
  }
  card.setFixedFooter(footer());
  return card.build();
}

// Always-visible footer: New task (primary) + Open DoIt.
function footer() {
  return CardService.newFixedFooter()
    .setPrimaryButton(CardService.newTextButton().setText('＋ New task')
      .setOnClickAction(CardService.newAction().setFunctionName('onNewTask')))
    .setSecondaryButton(CardService.newTextButton().setText('Open DoIt')
      .setOpenLink(CardService.newOpenLink().setUrl(DOIT_URL + '/')));
}

function taskSection(title, tasks, today) {
  var s = CardService.newCardSection().setHeader(title);
  tasks.forEach(function (t) {
    var bits = [];
    if (t.due && t.due < today) bits.push(daysOverdue(t.due, today));
    if (t.context) bits.push(t.context);
    if (t.who) bits.push('@' + t.who);
    if (t.priority === 'top' || t.priority === 'high') bits.push(t.priority === 'top' ? '‼ top' : '! high');
    s.addWidget(CardService.newDecoratedText()
      .setText(esc(t.description))
      .setBottomLabel(bits.join('  ·  '))
      .setWrapText(true)
      .setOnClickAction(CardService.newAction().setFunctionName('onOpenTask').setParameters({ id: t.id }))
      .setButton(CardService.newImageButton()
        .setAltText('Mark done')
        .setMaterialIcon(CardService.newMaterialIcon().setName('radio_button_unchecked'))
        .setOnClickAction(CardService.newAction().setFunctionName('onComplete')
          .setParameters({ id: t.id, desc: t.description.slice(0, 80) }))));
  });
  return s;
}

function daysOverdue(due, today) {
  var n = Math.round((Date.parse(today) - Date.parse(due)) / 86400000);
  return n === 1 ? '1 day overdue' : n + ' days overdue';
}

// Detail view for one task (pushed on top; Gmail shows a back arrow).
function buildTaskCard(t) {
  var today = todayIso();
  var card = CardService.newCardBuilder()
    .setHeader(CardService.newCardHeader().setTitle('Task details'));
  var s = CardService.newCardSection();
  s.addWidget(CardService.newTextParagraph().setText('<b>' + esc(t.description) + '</b>'));
  var due = t.due ? (t.due < today ? t.due + ' (' + daysOverdue(t.due, today) + ')' : t.due === today ? 'Today' : t.due) : 'No date';
  s.addWidget(CardService.newDecoratedText().setTopLabel('Due').setText(esc(due)));
  [['Context', t.context], ['Priority', t.priority], ['Repeats', t.recurrence],
   ['Whose job', t.who ? '@' + t.who : ''], ['Status', t.status], ['Project', t.project]]
    .forEach(function (kv) {
      if (kv[1]) s.addWidget(CardService.newDecoratedText().setTopLabel(kv[0]).setText(esc(kv[1])));
    });
  card.addSection(s);
  if (t.notes) {
    card.addSection(CardService.newCardSection().setHeader('Notes')
      .addWidget(CardService.newTextParagraph().setText(notesHtml(t.notes))));
  }
  var p = { id: t.id, desc: t.description.slice(0, 80) };
  card.addSection(CardService.newCardSection()
    .addWidget(CardService.newButtonSet()
      .addButton(CardService.newTextButton().setText('✓ Complete')
        .setTextButtonStyle(CardService.TextButtonStyle.FILLED)
        .setOnClickAction(CardService.newAction().setFunctionName('onComplete').setParameters(p)))
      .addButton(CardService.newTextButton().setText('Tomorrow')
        .setOnClickAction(CardService.newAction().setFunctionName('onSnooze')
          .setParameters({ id: t.id, desc: p.desc, to: 'tomorrow' })))
      .addButton(CardService.newTextButton().setText('Next week')
        .setOnClickAction(CardService.newAction().setFunctionName('onSnooze')
          .setParameters({ id: t.id, desc: p.desc, to: 'nextweek' })))));
  card.setFixedFooter(CardService.newFixedFooter()
    .setPrimaryButton(CardService.newTextButton().setText('Open DoIt')
      .setOpenLink(CardService.newOpenLink().setUrl(DOIT_URL + '/'))));
  return card.build();
}

// Notes for a card: escaped text, links kept clickable, checklists as ☐/☑.
function notesHtml(notes) {
  return notes.split('\n').map(function (line) {
    var l = esc(line)
      .replace(/^(\s*)[-*+]\s+\[[xX]\]\s+/, '$1☑ ')
      .replace(/^(\s*)[-*+]\s+\[ \]\s+/, '$1☐ ')
      .replace(/^(\s*)[-*+]\s+/, '$1• ')
      .replace(/^#{1,6}\s+(.*)$/, '<b>$1</b>')
      .replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>')
      .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2">$1</a>');
    l = l.replace(/(^|[\s(])(https?:\/\/[^\s<]+)/g, function (m, pre, url) {
      return pre + '<a href="' + url + '">' + (url.length > 50 ? url.slice(0, 47) + '…' : url) + '</a>';
    });
    return l;
  }).join('<br>');
}

function buildNewTaskCard() {
  return CardService.newCardBuilder()
    .setHeader(CardService.newCardHeader().setTitle('New task'))
    .addSection(addSection(null, '', 'onQuickAdd'))
    .build();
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
      'Connect your DoIt list. In DoIt, open <b>Settings → AI Agents</b>, create a token with ' +
      '<b>read</b> and <b>write</b> ticked, and paste it here. It is stored privately in your Google account.'))
    .addWidget(CardService.newTextInput().setFieldName('token').setTitle('DoIt token (doit_…)'))
    .addWidget(CardService.newTextButton().setText('Save')
      .setTextButtonStyle(CardService.TextButtonStyle.FILLED)
      .setOnClickAction(CardService.newAction().setFunctionName('onSaveToken')));
  if (hasToken()) {
    s.addWidget(CardService.newTextButton().setText('Disconnect')
      .setOnClickAction(CardService.newAction().setFunctionName('onForgetToken')));
  }
  return CardService.newCardBuilder()
    .setHeader(CardService.newCardHeader().setTitle('DoIt settings'))
    .addSection(s).build();
}

// ── Actions ─────────────────────────────────────────────────

function onComplete(e) {
  var p = e.parameters;
  try {
    var r = api('post', '/api/v1/tasks/' + encodeURIComponent(p.id) + '/complete', {});
    var msg = 'Done: ' + p.desc + (r.next_occurrence ? ' (next: ' + r.next_occurrence.due + ')' : '');
    return refresh(msg, e);
  } catch (err) {
    return notify('Could not complete: ' + err.message);
  }
}

function onEmailTask(e) {
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().pushCard(buildEmailCard(e))).build();
}

function onNewTask(e) {
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().pushCard(buildNewTaskCard())).build();
}

function onOpenTask(e) {
  try {
    var t = api('get', '/api/v1/tasks/' + encodeURIComponent(e.parameters.id));
    return CardService.newActionResponseBuilder()
      .setNavigation(CardService.newNavigation().pushCard(buildTaskCard(t))).build();
  } catch (err) {
    return notify('Could not open: ' + err.message);
  }
}

function onSnooze(e) {
  var p = e.parameters, due = dueFor(p.to);
  try {
    api('patch', '/api/v1/tasks/' + encodeURIComponent(p.id), { due: due });
    return refresh('Snoozed: ' + p.desc + ' → ' + due, e);
  } catch (err) {
    return notify('Could not snooze: ' + err.message);
  }
}

function onQuickAdd(e) {
  return addTask(input(e, 'description'), input(e, 'due'), '', e);
}

function onAddFromEmail(e) {
  var info = currentMessage(e);
  var note = [
    info.from ? 'From: ' + info.from : '',
    info.subject ? 'Subject: ' + info.subject : '',
    info.link ? '[Open the email in Gmail](' + info.link + ')' : ''
  ].filter(String).join('\n');
  return addTask(input(e, 'description'), input(e, 'due'), note, e);
}

function addTask(desc, due, notes, e) {
  desc = cleanDescription(desc);
  if (!desc) return notify('Type a task first.');
  var body = { description: desc };
  var d = dueFor(due);
  if (d) body.due = d;
  if (notes) body.notes = notes;
  try {
    api('post', '/api/v1/tasks', body);
    return refresh('Added: ' + desc, e);
  } catch (err) {
    return notify('Could not add: ' + err.message);
  }
}

function onSaveToken(e) {
  var tok = (input(e, 'token') || '').replace(/\s+/g, '');   // strip pasted spaces / line breaks
  if (!/^doit_/.test(tok)) return notify('That doesn’t look like a DoIt token (it starts with doit_).');
  PropertiesService.getUserProperties().setProperty('DOIT_TOKEN', tok);
  try {
    api('get', '/api/v1/me');
  } catch (err) {
    PropertiesService.getUserProperties().deleteProperty('DOIT_TOKEN');
    return notify('DoIt rejected that token: ' + err.message);
  }
  return refresh('Connected to DoIt ✓', e);
}

function onForgetToken(e) {
  PropertiesService.getUserProperties().deleteProperty('DOIT_TOKEN');
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().updateCard(buildSettingsCard()))
    .setNotification(CardService.newNotification().setText('Disconnected.')).build();
}

// ── Helpers ─────────────────────────────────────────────────

// Gmail redraws the panel every time you open an email or go back to the
// inbox, so keep the list in the per-user cache for a couple of minutes
// instead of asking DoIt each time. Any change made from the panel clears it
// (see api()), so the panel never shows its own edits stale; edits made in
// the web app appear within LIST_CACHE_SECONDS.
var LIST_CACHE_SECONDS = 120;
function cachedList(today) {
  var cache = CacheService.getUserCache(), key = 'list:' + today;
  var hit = cache.get(key);
  if (hit) { try { return JSON.parse(hit); } catch (x) { /* fall through */ } }
  var res = api('get', '/api/v1/tasks?status=open&due_before=' + today + '&limit=50');
  var slim = { truncated: res.truncated, tasks: (res.tasks || []).map(function (t) {
    return { id: t.id, description: t.description, due: t.due, context: t.context,
             who: t.who, priority: t.priority };
  }) };
  var json = JSON.stringify(slim);
  if (json.length < 90000) cache.put(key, json, LIST_CACHE_SECONDS);   // cache values max ~100 KB
  return slim;
}
function clearListCache() {
  CacheService.getUserCache().remove('list:' + todayIso());
}

function api(method, path, body) {
  if (method !== 'get') clearListCache();   // any change → next redraw fetches fresh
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
    if (code === 401) m = 'token not accepted — reconnect in “DoIt settings” (⋮ menu).';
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

function refresh(msg, e) {
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().popToRoot().updateCard(buildHomeCard(e)))
    .setNotification(CardService.newNotification().setText(msg)).build();
}
