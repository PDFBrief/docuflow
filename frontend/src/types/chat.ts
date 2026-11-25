export type ChatInteraction = {
  type: 'edit_question' | 'edit_result' | 'draft_review' | 'draft_edit'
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
  conversationId: string | null
  messages: ChatMessage[]
  hasMore: boolean
  agentAvailable: boolean
  activeQuestionId: string | null
}
