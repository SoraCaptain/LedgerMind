import { useState } from 'react';
import { Navigate, useNavigate } from 'react-router-dom';
import { Wallet, Loader2, Eye, EyeOff, Moon, Sun, Languages } from 'lucide-react';
import { useAuth, useUser } from '../lib/auth';
import { parseApiError } from '../lib/api';
import { pickByTime, useTheme } from '../lib/theme';
import { toggleLang, useT } from '../lib/i18n';

type Mode = 'login' | 'register';

/** Account + password login/registration. Single responsive page:
 *  mobile fills the viewport (safe-area aware), desktop centers a card. */
export function Login() {
  const { login, register } = useAuth();
  const user = useUser();
  const navigate = useNavigate();
  const { mode: themeMode, toggle: toggleTheme, setMode: setThemeMode } = useTheme();
  const tr = useT();
  const [mode, setMode] = useState<Mode>('login');
  const [phone, setPhone] = useState('');
  const [password, setPassword] = useState('');
  const [name, setName] = useState('');
  const [inviteCode, setInviteCode] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [showPassword, setShowPassword] = useState(false);

  // Already authenticated (e.g. refresh on /login) — straight to the app.
  if (user) return <Navigate to="/" replace />;

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setError('');
    if (!phone.trim() || !password) {
      setError(tr('login.errEmpty'));
      return;
    }
    if (mode === 'register' && password.length < 6) {
      setError(tr('login.errShortPwd'));
      return;
    }
    if (mode === 'register' && !inviteCode.trim()) {
      setError(tr('login.errNoInvite'));
      return;
    }
    setBusy(true);
    try {
      if (mode === 'login') await login(phone.trim(), password);
      else await register(phone.trim(), password, inviteCode.trim(), name.trim() || undefined);
      // Each new login re-picks the mode from the local clock
      // (dark 18:00–08:00, light otherwise); a manual choice then applies
      // for the rest of the session and persists across reloads.
      setThemeMode(pickByTime());
      navigate('/', { replace: true });
    } catch (err) {
      setError(parseApiError(err) || tr('login.errFailed'));
    } finally {
      setBusy(false);
    }
  }

  const ThemeIcon = themeMode === 'light' ? Sun : Moon;

  return (
    <div className="fixed inset-0 flex flex-col items-center justify-center bg-surface px-4 pt-safe pb-safe relative">
      {/* Theme + language toggles (available pre-login) */}
      <div className="absolute top-3 right-3 flex items-center gap-1">
        <button
          onClick={toggleLang}
          title={tr('topbar.toLang')}
          aria-label={tr('topbar.toggleLang')}
          className="p-2 rounded-md text-gray-400 hover:text-gray-100
                     hover:bg-surface-light transition-colors"
        >
          <Languages className="w-5 h-5" />
        </button>
        <button
          onClick={toggleTheme}
          title={themeMode === 'light' ? tr('topbar.toDark') : tr('topbar.toLight')}
          aria-label={tr('topbar.toggleTheme')}
          className="p-2 rounded-md text-gray-400 hover:text-gray-100
                     hover:bg-surface-light transition-colors"
        >
          <ThemeIcon className="w-5 h-5" />
        </button>
      </div>
      <div className="w-full max-w-sm">
        {/* Brand */}
        <div className="flex flex-col items-center mb-8">
          <div className="w-14 h-14 rounded-2xl bg-blue-600 flex items-center justify-center mb-3">
            <Wallet className="w-7 h-7 text-white" />
          </div>
          <h1 className="text-2xl font-bold">LedgerMind</h1>
          <p className="text-sm text-gray-400 mt-1">{tr('login.tagline')}</p>
        </div>

        {/* Mode switch */}
        <div className="flex p-1 rounded-lg bg-surface-light mb-6" role="tablist">
          {(['login', 'register'] as const).map((m) => (
            <button
              key={m}
              role="tab"
              aria-selected={mode === m}
              onClick={() => { setMode(m); setError(''); }}
              className={`flex-1 py-2 text-sm font-medium rounded-md transition-colors ${
                mode === m ? 'bg-blue-600 text-white' : 'text-gray-400 hover:text-gray-200'
              }`}
            >
              {m === 'login' ? tr('login.loginTab') : tr('login.registerTab')}
            </button>
          ))}
        </div>

        <form onSubmit={onSubmit} className="space-y-4" noValidate>
          {mode === 'register' && (
            <Field
              id="auth-nickname"
              label={tr('login.nicknameLabel')}
              type="text"
              value={name}
              onChange={setName}
              placeholder={tr('login.nicknamePh')}
              autoComplete="nickname"
            />
          )}
          {mode === 'register' && (
            <Field
              id="auth-invite"
              label={tr('login.inviteLabel')}
              type="text"
              value={inviteCode}
              onChange={setInviteCode}
              placeholder={tr('login.invitePh')}
              autoComplete="off"
              required
            />
          )}
          <Field
            id="auth-phone"
            label={tr('login.phoneLabel')}
            type="tel"
            value={phone}
            onChange={setPhone}
            placeholder={tr('login.phonePh')}
            autoComplete="username"
            required
          />
          <div>
            <label htmlFor="auth-password" className="block text-sm text-slate-400 mb-1.5">
              {tr('login.passwordLabel')}
            </label>
            <div className="relative">
              <input
                id="auth-password"
                type={showPassword ? 'text' : 'password'}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder={mode === 'register' ? tr('login.passwordRegPh') : tr('login.passwordPh')}
                autoComplete={mode === 'register' ? 'new-password' : 'current-password'}
                required
                className="w-full px-3.5 py-2.5 pr-11 rounded-lg bg-surface-light border border-border
                           placeholder:text-gray-500 focus:outline-none focus:border-blue-500
                           focus:ring-1 focus:ring-blue-500 transition-colors"
              />
              <button
                type="button"
                aria-label={showPassword ? tr('login.hidePassword') : tr('login.showPassword')}
                onClick={() => setShowPassword((v) => !v)}
                className="absolute right-2 top-1/2 -translate-y-1/2 p-1.5 rounded-md
                           text-slate-500 hover:text-slate-300 transition-colors"
              >
                {showPassword ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
              </button>
            </div>
          </div>

          {error && (
            <div className="rounded-lg bg-red-500/10 border border-red-500/30 px-3 py-2 text-sm text-red-400">
              {error}
            </div>
          )}

          <button
            type="submit"
            disabled={busy}
            className="w-full py-3 rounded-lg bg-blue-600 text-white font-medium
                       disabled:opacity-50 disabled:cursor-not-allowed
                       enabled:hover:bg-blue-700 active:bg-blue-700 transition-colors
                       flex items-center justify-center gap-2"
          >
            {busy && <Loader2 className="w-4 h-4 animate-spin" />}
            {mode === 'login' ? tr('login.submitLogin') : tr('login.submitRegister')}
          </button>
        </form>

        <p className="mt-6 text-xs text-gray-500 text-center leading-relaxed">
          {mode === 'login' ? tr('login.footLogin') : tr('login.footRegister')}
        </p>
      </div>
    </div>
  );
}

function Field(props: {
  id: string;
  label: string;
  type: string;
  value: string;
  onChange: (v: string) => void;
  placeholder: string;
  autoComplete: string;
  required?: boolean;
}) {
  const { id, label, type, value, onChange, placeholder, autoComplete, required } = props;
  return (
    <div>
      <label htmlFor={id} className="block text-sm text-gray-400 mb-1.5">
        {label}
      </label>
      <input
        id={id}
        type={type}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        autoComplete={autoComplete}
        required={required}
        className="w-full px-3.5 py-2.5 rounded-lg bg-surface-light border border-border
                   placeholder:text-gray-500 focus:outline-none focus:border-blue-500
                   focus:ring-1 focus:ring-blue-500 transition-colors"
      />
    </div>
  );
}
