export type ChatMessage = {
  id: string
  clientMessageId: string
  role: 'user' | 'assistant'
  content: string
  createdAt: string
}
export type ChatHistory = {
  conversationId: string | null
  messages: ChatMessage[]
  hasMore: boolean
  agentAvailable: boolean
}
