export function ComingSoonPage({ title, milestone }: { title: string; milestone: string }) {
  return (
    <section className="space-y-2">
      <h1 className="text-2xl font-semibold">{title}</h1>
      <p className="text-slate-600">This page is built in milestone {milestone}.</p>
    </section>
  );
}
