const paths = {
  logo: "M3 15.5 8.2 9.8l3 2.6L19.5 4M14.5 4h5v5",
  overview: "M3.5 3.5h7v7h-7zM13.5 3.5h7v4h-7zM13.5 10.5h7v10h-7zM3.5 13.5h7v7h-7z",
  holdings: "M3 7h18v13H3zM8 7V4h8v3M3 12h18M10 12v2h4v-2",
  plan: "M9 4H5v17h14V4h-4M9 3h6v4H9zM8 12l2 2 5-5M8 17h8",
  account: "M4 5h14a2 2 0 0 1 2 2v11H4a2 2 0 0 1-2-2V6m0 1a2 2 0 0 1 2-2m16 5h-6v5h6m-4-2.5h.01",
  market: "M4 3v18h17M7 15l4-5 4 2 5-7",
  signals: "M2 12h4l3-7 4 14 3-7h6",
  score: "M4 17a8 8 0 1 1 16 0M12 15l4-4M5 17h14",
  news: "M4 4h14v16H4zM18 8h3v10a2 2 0 0 1-2 2M8 8h6M8 12h6M8 16h4",
  filter: "M3 5h18l-7 8v6l-4-2v-4z",
  etf: "M4 5h16v5H4zM4 14h16v5H4zM8 7.5h.01M8 16.5h.01M12 7.5h4M12 16.5h4",
  watch: "M6 4h12v17l-6-4-6 4z",
  backtest: "M4 20h16M6 17v-4m6 4V9m6 8V5M4 10l5-4 4 1 6-4",
  sim: "M8 3h8m-6 0v7l-5 8a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-8V3M8 16h8",
  ops: "M4 5h16v5H4zM4 14h16v5H4zM8 7.5h.01m0 9h.01M16 7.5h1M16 16.5h1",
  console: "M3 5h18v14H3zM7 9l3 3-3 3m6 0h4",
  reports: "M5 3h9l5 5v13H5zM14 3v5h5M8 12h8M8 16h6",
  settings: "M4 7h16M4 12h16M4 17h16M8 5v4m7 1v4m-5 1v4",
  search: "M16.5 16.5 21 21m-2.5-10a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0Z",
  chevron: "m9 5 7 7-7 7",
  close: "m6 6 12 12M18 6 6 18",
  clock: "M12 7v5l3 2m6-2a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z",
  arrow: "M4 12h15m-6-6 6 6-6 6",
} as const;

export type WorkspaceIconName = keyof typeof paths;

export function WorkspaceIcon({ name, size = 18, className }: {
  name: WorkspaceIconName;
  size?: number;
  className?: string;
}) {
  return (
    <svg className={className} width={size} height={size} viewBox="0 0 24 24" fill="none"
      stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={paths[name]} />
    </svg>
  );
}
