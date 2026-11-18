import { useEffect, useState } from 'react'
import type { Doc } from '../../types/workspace'
import { fetchUploadStatus } from '../../services/preparations'
import type { UploadProcessingStatus } from '../../services/preparations'

export type ProcessingView = {
  state: 'ready' | 'waiting' | 'running' | 'failed'
  queue?: UploadProcessingStatus['queue']
}

const ACTIVE = ['queued', 'running']

/**
 * Extraction, page summaries and embeddings of uploaded documents run in the
 * background worker. This polls every unfinished document (by version) until
 * it is done, and tells the list and the company-information panel its state.
 */
export function useDocumentProcessing(documents: Doc[]) {
  const [statuses, setStatuses] = useState<Record<string, UploadProcessingStatus>>({})
  const pending = documents.filter((doc) => doc.processingStatus !== 'completed'
    && (!statuses[doc.versionId] || ACTIVE.includes(statuses[doc.versionId].status)))
  const key = pending.map((doc) => `${doc.downloadUrl}|${doc.versionId}`).sort().join(',')

  useEffect(() => {
    if (!key) return
    const targets = key.split(',').map((item) => item.split('|') as [string, string])
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    async function poll() {
      const results = await Promise.allSettled(targets.map(([url]) => fetchUploadStatus(url, controller.signal)))
      if (controller.signal.aborted) return
      setStatuses((previous) => {
        const next = { ...previous }
        for (const result of results) if (result.status === 'fulfilled') next[result.value.versionId] = result.value
        return next
      })
      timer = setTimeout(() => { void poll() }, 3000)
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [key])

  function view(doc: Doc): ProcessingView {
    if (doc.processingStatus === 'completed') return { state: 'ready' }
    const status = statuses[doc.versionId]
    if (!status || status.status === 'queued') return { state: 'waiting', queue: status?.queue }
    if (status.status === 'running') return { state: 'running' }
    if (status.status === 'completed') return { state: 'ready' }
    return { state: 'failed' }
  }
  const states = documents.map((doc) => view(doc).state)
  return {
    view,
    processing: states.filter((state) => state === 'waiting' || state === 'running').length,
    failed: states.filter((state) => state === 'failed').length,
  }
}

/** "앞에 2개 (1개 진행 중)" — counts only; other users' work is never named. */
export function queueText(queue: { ahead: number | null; running: number; retrying?: boolean } | null | undefined) {
  if (!queue) return ''
  if (queue.retrying) return '잠시 후 다시 시도'
  const ahead = (queue.ahead ?? 0) + queue.running
  if (!ahead) return '곧 시작'
  return `앞에 ${ahead}개${queue.running ? ` (${queue.running}개 진행 중)` : ''}`
}
