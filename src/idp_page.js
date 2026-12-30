// The pages of idp: the sign-in form, and a notice (an error, or signed out).
// and the page that posts an answer to the application (response_mode=form_post).
// Everything that came from a request is escaped. No outside resources, and no script but the
// one line that submits that form.
const esc = (v) => String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

const layout = (title, body) => `<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>${esc(title)}</title>
<style>
 :root { color-scheme: light dark; }
 body { font: 16px/1.5 system-ui, sans-serif; max-width: 26rem; margin: 3rem auto; padding: 0 1rem; }
 h1 { font-size: 1.5rem; }
 label { display: block; margin: 1rem 0 .25rem; font-weight: 600; }
 input, select { width: 100%; box-sizing: border-box; font: inherit; padding: .5rem; }
 button { font: inherit; padding: .5rem 1.25rem; margin: 1.25rem 1rem 0 0; }
 .test { border-left: 4px solid #c60; padding: .25rem 1rem; }
 .error { border-left: 4px solid #c00; padding: .25rem 1rem; }
 .small { font-size: .85rem; overflow-wrap: anywhere; }
</style></head><body>
${body}
</body></html>
`;

const TEST_NOTE = '<p class="test"><strong>For software testing only.</strong> Use the made-up user a tester ' +
  'gave you. Never type a real password here.</p>';

const inputs = (fields) => Object.entries(fields).map(([k, v]) => `<input type="hidden" name="${esc(k)}" value="${esc(v)}">`).join('\n');

// A way back to the application: a link, or for form_post a button that posts.
const wayBack = (to, id, text) => (to.url ? `<a id="${id}" href="${esc(to.url)}" rel="noreferrer">${esc(text)}</a>`
  : `<form method="post" action="${esc(to.post)}">\n${inputs(to.fields)}\n<button type="submit" id="${id}">${esc(text)}</button></form>`);

// fields: the authorization request, carried through the form as hidden inputs.
function signIn({ action, fields, client, host, user, error, cancel, methods, chosen, asks, meets }) {
  const option = (value, text) => `<option value="${esc(value)}"${(chosen || '') === value ? ' selected' : ''}>${esc(text)}</option>`;
  const choice = methods.length ? `<label for="method">How this sign-in was made</label>
<select id="method" name="method">
${option('', meets ? `Default: the user's own, or ${meets} as asked` : "Default: the user's own")}
${methods.map((m) => option(m.name, `${m.name} (${m.says})`)).join('\n')}
${option('none', 'none (say nothing)')}
</select>` : '';
  return layout('Test sign-in', `<h1>Test sign-in</h1>
${TEST_NOTE}
${error ? `<p class="error" role="alert">${esc(error)}</p>` : ''}
<form method="post" action="${esc(action)}">
${inputs(fields)}
<label for="username">User name</label>
<input id="username" name="username" value="${esc(user || '')}" autocomplete="off" autocapitalize="none" spellcheck="false" required${user ? '' : ' autofocus'}>
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="off" required${user ? ' autofocus' : ''}>
${choice}
${asks ? `<p class="small">The application asks for the level <strong>${esc(asks)}</strong>.</p>` : ''}
<button type="submit" id="signin">Sign in</button>${cancel.url ? ' ' + wayBack(cancel, 'cancel', 'Cancel') : ''}
</form>
${cancel.url ? '' : wayBack(cancel, 'cancel', 'Cancel')}
<p class="small">Signing in to client <strong>${esc(client)}</strong>, then returning to <strong>${esc(host)}</strong>.</p>`);
}

function notice({ title, text, detail, link }) {
  return layout(title, `<h1>${esc(title)}</h1>
${TEST_NOTE}
<p>${esc(text)}</p>
${detail ? `<p class="small"><code>${esc(detail)}</code></p>` : ''}
${link ? `<div>${wayBack(link, 'continue', `Continue to ${link.host}`)}</div>` : ''}`);
}

function post({ post: to, fields, host, script }) {
  return layout('Returning to the application', `<h1>Returning to ${esc(host)}</h1>
<form method="post" action="${esc(to)}">
${inputs(fields)}
<noscript><button type="submit">Continue</button></noscript>
</form>
<script>${script}</script>`);
}

module.exports = { signIn, notice, post };
