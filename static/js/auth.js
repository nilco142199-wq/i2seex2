/**
 * Auth – lecturer password (only when the server has INSTRUCTOR_PASSWORD, e.g. on Render).
 *
 *   await Auth.load()                → asks the server whether a password is needed and if we're logged in
 *   await Auth.ensureInstructor()    → true when lecturer mode may open (asks for the password if needed)
 *
 * On your own computer (no password set) everything stays open, exactly as before.
 * The password is checked by the server; the browser only keeps an HttpOnly cookie it cannot read.
 */
const Auth = {
  enabled: false,
  isInstructor: true,
  exportKey: null,
  _pending: null,

  async load() {
    try {
      const info = await fetch('/api/server-info', { cache: 'no-store' }).then(r => r.json());
      this.enabled = !!info.instructor_auth;
      this.isInstructor = !this.enabled || !!info.is_instructor;
      this.exportKey = info.export_key || null;
    } catch (e) {
      this.enabled = false;
      this.isInstructor = true;
    }
    return this;
  },

  /** Resolves true if lecturer mode may be shown. Shows the password window at most once at a time. */
  ensureInstructor() {
    if (!this.enabled || this.isInstructor) return Promise.resolve(true);
    if (!this._pending) this._pending = this._ask().finally(() => { this._pending = null; });
    return this._pending;
  },

  async logout() {
    try { await fetch('/api/instructor/logout', { method: 'POST' }); } catch (e) { /* offline */ }
    this.isInstructor = !this.enabled;
    this.exportKey = null;
  },

  _ask() {
    return new Promise((resolve) => {
      const wrap = document.createElement('div');
      wrap.id = 'auth-modal';
      wrap.className = 'fixed inset-0 z-[100] flex items-center justify-center p-4';
      wrap.style.background = 'rgba(22,35,63,.72)';
      wrap.innerHTML = `
        <form class="bg-white rounded-2xl p-6 w-full max-w-sm space-y-4" style="box-shadow:6px 6px 0 #ffe14d" novalidate>
          <div>
            <h2 class="text-lg font-bold text-slate-900">Lecturer password</h2>
            <p class="text-sm text-slate-600 mt-1">Instructor mode is for the lecturer. Students use Student mode – no password needed.</p>
          </div>
          <input type="password" name="password" autocomplete="current-password" required
                 class="w-full px-3 py-2.5 rounded-xl border text-sm" placeholder="Password">
          <p class="auth-error text-sm text-rose-700 hidden"></p>
          <div class="flex gap-2 justify-end">
            <button type="button" data-cancel class="px-4 py-2 rounded-xl border text-sm">Use Student mode</button>
            <button type="submit" class="px-4 py-2 rounded-xl bg-indigo-600 text-white text-sm font-semibold">Log in</button>
          </div>
        </form>`;
      document.body.appendChild(wrap);
      const form = wrap.querySelector('form');
      const input = form.password;
      const err = form.querySelector('.auth-error');
      setTimeout(() => input.focus(), 50);
      const close = (ok) => { wrap.remove(); resolve(ok); };
      form.querySelector('[data-cancel]').addEventListener('click', () => close(false));
      form.addEventListener('submit', async (e) => {
        e.preventDefault();
        const btn = form.querySelector('button[type=submit]');
        btn.disabled = true;
        try {
          const res = await fetch('/api/instructor/login', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ password: input.value })
          });
          const data = await res.json().catch(() => ({}));
          if (res.ok && data.success) {
            this.isInstructor = true;
            this.exportKey = data.export_key || null;
            close(true);
          } else {
            err.textContent = data.error || 'Wrong password.';
            err.classList.remove('hidden');
            input.select();
          }
        } catch (ex) {
          err.textContent = 'No connection to the server – try again.';
          err.classList.remove('hidden');
        }
        btn.disabled = false;
      });
    });
  }
};
