export type ChatMessage = {
  turnId: string
  id: string
  clientMessageId: string
  role: 'user' | 'assistant'
  content: string
  createdAt: string
}
export type ChatReply = ChatMessage & { assistantMessage: ChatMessage }
export type ChatHistory = {
  conversationId: string | null
  messages: ChatMessage[]
  hasMore: boolean
  agentAvailable: boolean
}
