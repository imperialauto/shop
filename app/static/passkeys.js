// Passkeys: the browser asks for Face ID, Touch ID or a security key, and the server checks the answer.
(function () {
  function toBytes(text) {
    var b64 = text.replace(/-/g, '+').replace(/_/g, '/');
    b64 += '='.repeat((4 - (b64.length % 4)) % 4);
    var raw = atob(b64), out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out.buffer;
  }
  function toText(buffer) {
    var bytes = new Uint8Array(buffer), raw = '';
    for (var i = 0; i < bytes.length; i++) raw += String.fromCharCode(bytes[i]);
    return btoa(raw).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }
  function post(url, body) {
    return fetch(url, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
      body: JSON.stringify(body || {})}).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (data) {
          if (!r.ok) throw new Error(data.error || data.detail || 'Something went wrong. Try again.');
          return data;
        });
      });
  }
  function descriptors(list) {
    return (list || []).map(function (c) { return Object.assign({}, c, {id: toBytes(c.id)}); });
  }
  function credentialJson(cred) {
    var r = cred.response, out = {id: cred.id, rawId: toText(cred.rawId), type: cred.type,
      clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
      authenticatorAttachment: cred.authenticatorAttachment || null, response: {clientDataJSON: toText(r.clientDataJSON)}};
    if (r.attestationObject) {
      out.response.attestationObject = toText(r.attestationObject);
      out.response.transports = r.getTransports ? r.getTransports() : [];
    } else {
      out.response.authenticatorData = toText(r.authenticatorData);
      out.response.signature = toText(r.signature);
      out.response.userHandle = r.userHandle ? toText(r.userHandle) : null;
    }
    return out;
  }
  function add(name) {
    return post('/settings/passkeys/register/options').then(function (o) {
      o.challenge = toBytes(o.challenge);
      o.user.id = toBytes(o.user.id);
      o.excludeCredentials = descriptors(o.excludeCredentials);
      return navigator.credentials.create({publicKey: o});
    }).then(function (cred) {
      return post('/settings/passkeys/register', {credential: credentialJson(cred), name: name});
    });
  }
  function use(optionsUrl, finishUrl, extra) {
    return post(optionsUrl).then(function (o) {
      o.challenge = toBytes(o.challenge);
      o.allowCredentials = descriptors(o.allowCredentials);
      return navigator.credentials.get({publicKey: o});
    }).then(function (cred) {
      return post(finishUrl, Object.assign({credential: credentialJson(cred)}, extra || {}));
    });
  }
  function wire(button) {
    var status = document.getElementById(button.getAttribute('data-status') || 'passkey-status');
    if (!window.PublicKeyCredential) {
      button.disabled = true;
      if (status) status.textContent = "This browser can't use passkeys. Try Safari or Chrome on your phone or computer.";
      return;
    }
    button.addEventListener('click', function () {
      var action = button.getAttribute('data-passkey');
      button.disabled = true;
      if (status) status.textContent = 'Follow the prompt on your device…';
      var job;
      if (action === 'add') {
        var field = document.getElementById('passkey-name');
        job = add(field ? field.value : '');
      } else if (action === 'login') {
        job = use('/login/passkey/options', '/login/passkey');
      } else {
        job = use('/settings/passkeys/confirm/options', '/settings/passkeys/confirm', {next: button.getAttribute('data-next') || ''});
      }
      job.then(function (data) { window.location.assign(data.next || '/dashboard'); })
        .catch(function (err) {
          button.disabled = false;
          var cancelled = err && (err.name === 'NotAllowedError' || err.name === 'AbortError');
          if (status) status.textContent = cancelled ? 'Cancelled. Tap the button to try again.' : (err.message || 'Something went wrong. Try again.');
        });
    });
  }
  document.querySelectorAll('[data-passkey]').forEach(wire);
})();
