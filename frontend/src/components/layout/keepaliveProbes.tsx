import { useState } from 'react';
import { Link } from 'react-router-dom';

/** Stateful stand-in for a nav page: a click counter (observes whether the
 *  page's state survives navigation) plus links for driving navigation. */
export function makeProbe(name: string) {
  const links: Array<[string, string]> =
    name === 'dashboard'
      ? [
          ['/transactions', 'to-transactions'],
          ['/accounts/5', 'to-detail'],
        ]
      : [
          ['/', 'to-dashboard'],
          ['/accounts/5', 'to-detail'],
        ];
  return function Probe() {
    const [count, setCount] = useState(0);
    return (
      <>
        <span data-testid={`count-${name}`}>{count}</span>
        <button data-testid={`inc-${name}`} onClick={() => setCount((c) => c + 1)} />
        {links.map(([to, id]) => (
          <Link key={id} data-testid={id} to={to}>
            {id}
          </Link>
        ))}
      </>
    );
  };
}
