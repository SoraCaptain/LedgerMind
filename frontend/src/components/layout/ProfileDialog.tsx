import { useRef, useState } from 'react';
import type { ChangeEvent } from 'react';
import { Camera } from 'lucide-react';
import { api, parseApiError } from '../../lib/api';
import { useAuth, useUser } from '../../lib/auth';
import type { AuthUser } from '../../lib/auth';
import { useT } from '../../lib/i18n';

/** Profile edit modal — avatar upload (pick = upload immediately) + nickname rename. */
export function ProfileDialog({ onClose }: { onClose: () => void }) {
  const { updateUser } = useAuth();
  const user = useUser();
  const tr = useT();
  const fileRef = useRef<HTMLInputElement>(null);
  const [name, setName] = useState(user?.name ?? '');
  const [uploadingAvatar, setUploadingAvatar] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function onPickAvatar(e: ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    e.target.value = ''; // re-picking the same file must fire change again
    if (!file || !user) return;
    setUploadingAvatar(true);
    setError(null);
    try {
      const form = new FormData();
      form.append('file', file);
      updateUser(await api.upload<AuthUser>('/users/me/avatar', form));
    } catch (err) {
      setError(parseApiError(err));
    } finally {
      setUploadingAvatar(false);
    }
  }

  async function onSave() {
    if (!user) return;
    setSaving(true);
    setError(null);
    try {
      // avatar uploads already persisted on pick — Save only PUTs when the
      // nickname actually changed, then always closes
      if (name.trim() !== (user.name ?? '')) {
        updateUser(await api.put<AuthUser>('/users/me', { name: name.trim() }));
      }
      onClose();
    } catch (err) {
      setError(parseApiError(err));
      setSaving(false);
    }
  }

  const busy = uploadingAvatar || saving;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60" onClick={() => !busy && onClose()}>
      <div
        className="bg-surface border border-border rounded-lg p-5 w-[90%] max-w-sm shadow-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <h3 className="font-bold mb-4">{tr('profile.edit')}</h3>

        <div className="flex flex-col items-center gap-2 mb-4">
          <button
            onClick={() => fileRef.current?.click()}
            disabled={uploadingAvatar}
            className="relative w-16 h-16 rounded-full overflow-hidden group"
            aria-label={tr('profile.changeAvatar')}
          >
            {user?.avatar ? (
              <img src={user.avatar} alt="" className="w-full h-full object-cover" />
            ) : (
              <span
                className="w-full h-full bg-blue-600 text-white text-xl font-semibold
                              flex items-center justify-center"
              >
                {(user?.name || user?.phone || '?').slice(0, 1).toUpperCase()}
              </span>
            )}
            <span
              className="absolute inset-0 bg-black/50 items-center justify-center
                            group-hover:flex hidden"
            >
              <Camera className="w-5 h-5 text-white" />
            </span>
          </button>
          <button
            onClick={() => fileRef.current?.click()}
            disabled={uploadingAvatar}
            className="text-xs text-blue-400 hover:text-blue-300 disabled:opacity-50"
          >
            {uploadingAvatar ? tr('profile.avatarUploading') : tr('profile.changeAvatar')}
          </button>
          <input
            ref={fileRef}
            type="file"
            accept="image/*"
            className="hidden"
            onChange={onPickAvatar}
          />
        </div>

        <label className="flex flex-col gap-1 text-sm mb-4">
          <span className="text-gray-400">{tr('profile.nameLabel')}</span>
          <input
            className="bg-surface border border-border rounded px-3 py-2 text-sm
                       focus:outline-none focus:border-blue-500"
            maxLength={100}
            placeholder={tr('profile.namePh')}
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </label>

        {error && <p className="text-sm text-red-400 mb-3">{error}</p>}

        <div className="flex justify-end gap-2">
          <button
            className="px-4 py-1.5 rounded text-sm border border-border hover:bg-surface-muted disabled:opacity-50"
            onClick={onClose}
            disabled={busy}
          >
            {tr('common.cancel')}
          </button>
          <button
            className="px-4 py-1.5 rounded text-sm text-white bg-blue-600 hover:bg-blue-500 disabled:opacity-50"
            onClick={onSave}
            disabled={busy}
          >
            {saving ? tr('common.saving') : tr('common.save')}
          </button>
        </div>
      </div>
    </div>
  );
}
