export const DOCUMENT_UPLOAD_ACCEPT = '.zip,.pdf,.png,.jpg,.jpeg,.hwp,.hwpx,.docx,.xls,.xlsx,.pptx'

export function isSupportedUpload(file: File) {
  const extension = file.name.slice(file.name.lastIndexOf('.')).toLowerCase()
  return DOCUMENT_UPLOAD_ACCEPT.split(',').includes(extension)
}
