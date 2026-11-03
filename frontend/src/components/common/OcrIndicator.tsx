import type { OcrStatus } from '../../types/workspace'

const labels = { done: 'OCR 완료', running: 'OCR 처리중', pending: 'OCR 대기' }
export function OcrIndicator({ status }: { status: OcrStatus }) {
  return (
    <span
      className={'ocr-dot ocr-' + status}
      role="img"
      aria-label={labels[status]}
      title={labels[status]}
    />
  )
}
