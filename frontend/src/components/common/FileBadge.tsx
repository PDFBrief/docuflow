export function FileBadge({ ext }: { ext: string }) {
  const normalized = ext.toLowerCase()
  const kind = normalized.startsWith('hwp')
    ? 'hwp'
    : normalized.startsWith('doc')
      ? 'doc'
      : normalized.startsWith('xls')
        ? 'xls'
        : normalized === 'pdf'
          ? 'pdf'
          : 'other'
  return (
    <span className={'file-badge badge-' + kind}>
      {normalized.toUpperCase().slice(0, 4)}
    </span>
  )
}
