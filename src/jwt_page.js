// jwt/keys/upload - a page for people: choose or paste a private key, or have one made.
// The key goes from the browser straight to jwt/keys/save on this same API.
const PAGE = `<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><meta name="referrer" content="no-referrer">
<title>Save a signing key</title>
<style>
 :root { color-scheme: light dark; }
 body { font: 16px/1.5 system-ui, sans-serif; max-width: 44rem; margin: 2rem auto; padding: 0 1rem; }
 label { display: block; margin: 1rem 0 .25rem; font-weight: 600; }
 textarea, input[type=text], input[type=password], select { width: 100%; box-sizing: border-box; font: inherit; padding: .5rem; }
 textarea { font-family: ui-monospace, monospace; font-size: .85rem; min-height: 9rem; }
 button { font: inherit; padding: .5rem 1rem; margin: 1rem .5rem 0 0; }
 .note { border-left: 4px solid #c60; padding: .25rem 1rem; }
 pre { white-space: pre-wrap; word-break: break-all; border: 1px solid #8886; padding: 1rem; }
</style></head><body>
<h1>Save a signing key</h1>
<p class="note">For test environments only. Never use a production key: anyone who learns the signing
reference you are given can sign tokens with it.</p>
<label for="file">Private key file (PEM or JWK)</label><input type="file" id="file">
<label for="text">or paste it</label><textarea id="text" spellcheck="false" autocomplete="off"></textarea>
<label for="password">Password, if the key is encrypted</label><input type="password" id="password" autocomplete="off">
<label for="kid">Key id (kid) the application expects; blank to work one out from the key</label><input type="text" id="kid" autocomplete="off">
<button id="save">Save this key</button>
<label for="alg">or make a new key pair</label>
<select id="alg"><option>RS256</option><option>PS256</option><option>ES256</option><option>ES384</option><option>EdDSA</option></select>
<button id="create">Create and save</button>
<pre id="out" aria-live="polite">Nothing sent yet.</pre>
<script>
 var BASE = {BASE_JSON};
 function $(id) { return document.getElementById(id); }
 function show(t) { $('out').textContent = t; }
 function send(path, params, body) {
  var q = Object.keys(params).filter(function (k) { return params[k]; })
   .map(function (k) { return k + '=' + encodeURIComponent(params[k]); }).join('&');
  show('Working...');
  fetch(BASE + path + (q ? '?' + q : ''), body === undefined ? {} : { method: 'POST', headers: { 'Content-Type': 'text/plain' }, body: body })
   .then(function (r) { return r.json(); })
   .then(function (b) { show(JSON.stringify(b, null, 2)); if (b.ref) { $('text').value = ''; $('password').value = ''; $('file').value = ''; } })
   .catch(function (e) { show('Failed: ' + e.message); });
 }
 $('file').addEventListener('change', function () {
  var f = this.files[0]; if (!f) return;
  f.text().then(function (t) { $('text').value = t; });
 });
 $('save').addEventListener('click', function () {
  if (!$('text').value.trim()) { show('Choose a file or paste a key first.'); return; }
  send('/keys/save', { kid: $('kid').value.trim(), password: $('password').value }, $('text').value);
 });
 $('create').addEventListener('click', function () { send('/keys/create', { kid: $('kid').value.trim(), alg: $('alg').value }); });
</script></body></html>
`;

const page = (base) => PAGE.replace('{BASE_JSON}', () => JSON.stringify(base).replace(/</g, '\\u003c'));

module.exports = { page };
