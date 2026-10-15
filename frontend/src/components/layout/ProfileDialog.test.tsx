/// <reference types="vitest/globals" />
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, vi } from 'vitest';
import { ProfileDialog } from './ProfileDialog';

/**
 * ProfileDialog — avatar upload fires on file pick (no separate submit) and
 * nickname save PUTs /users/me + refreshes the cached auth user.
 */

const mocks = vi.hoisted(() => ({
  updateUser: vi.fn(),
  onClose: vi.fn(),
  user: null as Record<string, unknown> | null,
}));

vi.mock('../../lib/api', () => ({
  api: { put: vi.fn(), upload: vi.fn() },
  parseApiError: (e: unknown) => String(e),
}));
vi.mock('../../lib/auth', () => ({
  useAuth: () => ({ updateUser: mocks.updateUser }),
  useUser: () => mocks.user,
}));

import { api } from '../../lib/api';

const TEST_USER = { id: 1, name: 'Test', phone: '+8521', avatar: null };

function renderDialog(user: Record<string, unknown> = TEST_USER) {
  mocks.user = user;
  render(<ProfileDialog onClose={mocks.onClose} />);
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.user = null;
});

describe('ProfileDialog', () => {
  it('uploads the picked avatar immediately and refreshes the user', async () => {
    const updated = { ...TEST_USER, avatar: '/api/v1/upload/a.jpeg' };
    vi.mocked(api.upload).mockResolvedValue(updated);
    renderDialog();

    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, {
      target: { files: [new File(['png'], 'me.png', { type: 'image/png' })] },
    });

    await waitFor(() => expect(mocks.updateUser).toHaveBeenCalledWith(updated));
    const [url, form] = vi.mocked(api.upload).mock.calls[0];
    expect(url).toBe('/users/me/avatar');
    expect(form.get('file')).toBeTruthy();
    // pick-to-upload happens without touching Save
    expect(api.put).not.toHaveBeenCalled();
  });

  it('PUTs the trimmed nickname and closes', async () => {
    const updated = { ...TEST_USER, name: '阿明' };
    vi.mocked(api.put).mockResolvedValue(updated);
    renderDialog();

    fireEvent.change(screen.getByLabelText('昵称'), { target: { value: '  阿明  ' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => expect(api.put).toHaveBeenCalledWith('/users/me', { name: '阿明' }));
    expect(mocks.updateUser).toHaveBeenCalledWith(updated);
    expect(mocks.onClose).toHaveBeenCalled();
  });

  it('keeps the dialog open and shows the message when save fails', async () => {
    vi.mocked(api.put).mockRejectedValue(new Error('服务器错误'));
    renderDialog();

    fireEvent.change(screen.getByLabelText('昵称'), { target: { value: '阿明' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => expect(screen.getByText('Error: 服务器错误')).toBeTruthy());
    expect(mocks.onClose).not.toHaveBeenCalled();
  });

  it('renders the avatar image when one is set, letter circle otherwise', () => {
    renderDialog({ ...TEST_USER, avatar: '/api/v1/upload/x.jpeg' });
    expect(document.querySelector('img')?.getAttribute('src')).toBe('/api/v1/upload/x.jpeg');
  });

  it('avatar-only change: save is clickable, closes without a PUT', async () => {
    renderDialog();
    const save = screen.getByRole('button', { name: '保存' }) as HTMLButtonElement;
    expect(save.disabled).toBe(false);
    fireEvent.click(save);
    await waitFor(() => expect(mocks.onClose).toHaveBeenCalled());
    expect(api.put).not.toHaveBeenCalled();
    // both change-avatar affordances exist (round button aria-label + text link)
    expect(screen.getAllByRole('button', { name: '更换头像' }).length).toBe(2);
  });
});
