export function Icon({ name, size = 20 }: { name: string; size?: number }) {
  const paths: Record<string, string> = {
    download: 'M12 3v13 M7 11l5 5 5-5 M3 17v4h18v-4', 
    refresh: 'M20 7v5h-5 M4 17v-5h5 M6.1 7a7 7 0 0 1 11.6-1L20 9 M4 15l2.3 3A7 7 0 0 0 17.9 17', 
    chat: 'M21 11a8 8 0 0 1-8 8H7l-4 3V11a9 9 0 0 1 18 0 M8 10h8 M8 14h5',
    grid: 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
    folder: 'M3 7V5h6l2 2h10v13H3z',
    search: 'M21 21l-5-5 M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0',
    arrow: 'M5 12h14 M13 6l6 6-6 6',
    paperclip: 'M21 11l-8.5 8.5a6 6 0 0 1-8.5-8.5l9-9a4 4 0 0 1 5.7 5.7l-9 9a2 2 0 0 1-2.8-2.8l8.5-8.5',
    upload: 'M12 16V3 M7 8l5-5 5 5 M3 16v5h18v-5',
    file: 'M5 3h9l5 5v13H5z M14 3v6h5 M8 13h8 M8 17h5',
    check: 'M5 12l4 4L19 6',
    plus: 'M12 5v14 M5 12h14',
    clock: 'M12 7v5l3 2 M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0',
    chevron: 'M9 5l7 7-7 7',
    back: 'M19 12H5 M11 6l-6 6 6 6',
    settings: 'M4 7h16 M4 17h16 M8 4v6 M16 14v6',
    close: 'M6 6l12 12 M18 6 6 18',
  }
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={paths[name] || paths.file} />
    </svg>
  )
}
