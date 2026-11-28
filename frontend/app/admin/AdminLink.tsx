'use client';

import Link from 'next/link';
import { useEffect, useState } from 'react';
import { getMe } from '@/lib/api';

/** "⚙ Connections" link to the admin console, rendered only for users with the admin role. */
export default function AdminLink({ className = 'tab' }: { className?: string }) {
  const [admin, setAdmin] = useState(false);
  useEffect(() => {
    let live = true;
    getMe().then((m) => { if (live) setAdmin(m.roles.includes('admin')); }).catch(() => {});
    return () => { live = false; };
  }, []);
  if (!admin) return null;
  return <Link href="/admin" className={className} title="Connections & runs (admin)"><span aria-hidden="true">⚙</span> Connections</Link>;
}
