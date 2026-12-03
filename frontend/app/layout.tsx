import type { Metadata } from 'next';
import './globals.css';

export const metadata: Metadata = {
  title: 'OntologyBuilder',
  description: 'Governed knowledge graph & ontology builder on Amazon Neptune',
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
