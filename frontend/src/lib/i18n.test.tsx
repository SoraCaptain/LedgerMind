/// <reference types="vitest/globals" />
import { act, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import en from './locales/en';
import zh from './locales/zh';
import { LANG_STORAGE_KEY, getLang, setLang, t, toggleLang, useT } from './i18n';

/** The two dictionaries must cover the exact same key set — the type system
 *  enforces it at compile time; this locks it at runtime too. */
describe('locale parity', () => {
  it('en covers every zh key and nothing more', () => {
    expect(Object.keys(en).sort()).toEqual(Object.keys(zh).sort());
  });

  it('no empty strings in either dictionary', () => {
    for (const [k, v] of Object.entries(zh)) expect(v.length, `zh.${k}`).toBeGreaterThan(0);
    for (const [k, v] of Object.entries(en)) expect(v.length, `en.${k}`).toBeGreaterThan(0);
  });
});

describe('i18n store', () => {
  afterEach(() => {
    act(() => {
      setLang('zh');
    });
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  it('defaults to zh', () => {
    expect(getLang()).toBe('zh');
    expect(t('common.cancel')).toBe('取消');
  });

  it('setLang switches translation, persists, and mirrors <html lang>', () => {
    act(() => setLang('en'));
    expect(getLang()).toBe('en');
    expect(t('common.cancel')).toBe('Cancel');
    expect(localStorage.getItem(LANG_STORAGE_KEY)).toBe('en');
    expect(document.documentElement.lang).toBe('en');

    act(() => setLang('zh'));
    expect(t('common.cancel')).toBe('取消');
    expect(document.documentElement.lang).toBe('zh');
  });

  it('toggleLang flips zh ↔ en', () => {
    act(() => toggleLang());
    expect(getLang()).toBe('en');
    act(() => toggleLang());
    expect(getLang()).toBe('zh');
  });

  it('t() interpolates {name} params', () => {
    expect(t('cat.editAria', { name: '餐饮' })).toBe('编辑 餐饮');
    act(() => setLang('en'));
    expect(t('cat.editAria', { name: '餐饮' })).toBe('Edit 餐饮');
  });
});

describe('useT subscription', () => {
  afterEach(() => {
    act(() => {
      setLang('zh');
    });
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  it('re-renders subscribed components when the language toggles', () => {
    function Probe() {
      const tr = useT();
      return <p>{tr('nav.dashboard')}</p>;
    }
    render(<Probe />);
    expect(screen.getByText('首页')).toBeTruthy();
    act(() => setLang('en'));
    expect(screen.getByText('Dashboard')).toBeTruthy();
  });
});
