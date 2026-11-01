'use client';

import { useEffect, useState } from 'react';
import { getMe, logout, Me } from '@/lib/api';

export default function UserMenu({ dark = true }: { dark?: boolean }) {
  const [me, setMe] = useState<Me | null>(null);
  useEffect(() => { getMe().then(setMe).catch(() => {}); }, []);
  if (!me) return null;
  return (
    <div className={dark ? 'user-menu' : 'user-menu light'}>
      <span className="avatar">{me.user.slice(0, 1).toUpperCase()}</span>
      <span>{me.user}<small>{me.roles.join(', ')}</small></span>
      {me.mode === 'local' && <button className="ghost small-btn" onClick={logout}>Sign out</button>}
    </div>
  );
}
