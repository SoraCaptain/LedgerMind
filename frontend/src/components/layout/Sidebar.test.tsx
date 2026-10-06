/// <reference types="vitest/globals" />
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { Sidebar } from './Sidebar';

function renderSidebar() {
  return render(
    <MemoryRouter>
      <Sidebar />
    </MemoryRouter>,
  );
}

describe('Sidebar', () => {
  // The TopBar draws border-b on its header outside the md:h-14 bar; mirror
  // that here — border-box takes border-b on the h-14 row itself out of the 56px.
  it('brand row is h-14 with the border on its wrapper, like the TopBar', () => {
    renderSidebar();
    const row = screen.getByText(/LedgerMind/).closest('div') as HTMLElement;
    expect(row.className).toContain('h-14');
    expect(row.parentElement?.className).toMatch(/\bborder-b\b/);
    expect(row.className).not.toMatch(/\bborder-b\b/);
    // padding must never define the row height
    expect(row.className).not.toMatch(/\b(py|pt|pb|p)-/);
  });
});
