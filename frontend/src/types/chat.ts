export type ChatInteraction = {
  type: 'edit_question' | 'edit_result'
  questionId?: string
  kind?: string
  status?: string
  choices?: { label: string; answer: string }[]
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
