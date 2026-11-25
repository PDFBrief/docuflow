export type ChatInteraction = {
  type: 'edit_question' | 'draft_question' | 'edit_result' | 'draft_review' | 'draft_edit' | 'draft_job'
  jobId?: string
  inputMode?: 'choice' | 'text'
  prompt?: string
  questionId?: string
  kind?: string
  status?: string
  downloadUrl?: string | null
  canEditDraft?: boolean
  draftTitle?: string | null
  choices?: { label: string; answer: string }[]
  groups?: {
    category: 'analysis' | 'location' | 'evidence' | 'information'
    items: { fieldLabel: string | null; message: string }[]
  }[]
}
export type ChatMessage = {
  turnId: string
  id: string
  clientMessageId: string
  role: 'user' | 'assistant'
  content: string
  createdAt: string
  interaction?: ChatInteraction | null
}
export type ChatReply = ChatMessage & { assistantMessage: ChatMessage }
export type ChatHistory = {
  pendingRequest?: { clientMessageId: string; content: string; replyToQuestionId?: string | null; progress: ChatProgress } | null
  conversationId: string | null
  messages: ChatMessage[]
  hasMore: boolean
  agentAvailable: boolean
  activeQuestionId: string | null
  activeQuestion?: ChatMessage | null
}

export type ChatProgress = { stage: string; status: 'running' | 'completed' | 'failed'; completed?: number | null; total?: number | null }
