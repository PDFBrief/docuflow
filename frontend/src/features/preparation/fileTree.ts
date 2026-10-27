import type { Doc, Notice } from '../../types/workspace'

export type FileTreeNode = {
  id: string
  name: string
  kind: 'notice' | 'folder' | 'file'
  notice: Notice
  document?: Doc
  children: FileTreeNode[]
}

// Only user-uploaded documents are accepted here. Notice.files contains official
// attachments and must never be used as the personal explorer's data source.
export function buildFileTree(
  notices: Notice[],
  documents: Record<string, Doc[]>,
  search: string,
): FileTreeNode[] {
  const query = search.trim().toLocaleLowerCase()
  return notices.flatMap((notice) => {
    const files = documents[notice.id] || []
    const matchesNotice = notice.title.toLocaleLowerCase().includes(query)
    const matching = files.filter(
      (file) =>
        !query ||
        matchesNotice ||
        [file.name, file.relativePath || '', file.category]
          .join(' ')
          .toLocaleLowerCase()
          .includes(query),
    )
    if (query && !matchesNotice && !matching.length) return []
    const root: FileTreeNode = {
      id: 'notice:' + notice.id,
      name: notice.title,
      kind: 'notice',
      notice,
      children: [],
    }
    for (const file of matching) {
      const segments = (file.relativePath || file.name)
        .replaceAll('\\', '/')
        .split('/')
        .filter((part) => part && part !== '.' && part !== '..')
      if (segments.length) segments[segments.length - 1] = file.name
      else segments.push(file.name)
      if (file.category !== '미분류') segments.unshift(file.category)
      let parent = root
      let path = ''
      for (const segment of segments.slice(0, -1)) {
        path += '/' + segment
        const id = 'folder:' + notice.id + ':' + path
        let folder = parent.children.find(
          (child) => child.kind === 'folder' && child.id === id,
        )
        if (!folder) {
          folder = { id, name: segment, kind: 'folder', notice, children: [] }
          parent.children.push(folder)
        }
        parent = folder
      }
      parent.children.push({
        id: 'file:' + notice.id + ':' + file.id,
        name: file.name,
        kind: 'file',
        notice,
        document: file,
        children: [],
      })
    }
    const sort = (node: FileTreeNode) => {
      node.children.sort(
        (a, b) =>
          Number(a.kind === 'file') - Number(b.kind === 'file') ||
          a.name.localeCompare(b.name, 'ko'),
      )
      node.children.forEach(sort)
    }
    sort(root)
    return [root]
  })
}
export function countTreeFiles(node: FileTreeNode): number {
  return node.kind === 'file'
    ? 1
    : node.children.reduce((total, child) => total + countTreeFiles(child), 0)
}
