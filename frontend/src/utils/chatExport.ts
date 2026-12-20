/**
 * Formats the active chat conversation as clean Markdown for clipboard export.
 * Strips fenced `json+a2ui` payloads so exported notes remain readable.
 */

export interface ExportableMessage {
  sender: 'user' | 'assistant';
  text: string;
  timestamp?: string;
}

const A2UI_FENCE_REGEX = /```json\+a2ui[\s\S]*?```/gi;

function cleanMessageText(raw: string): string {
  let cleaned = (raw || '').replace(A2UI_FENCE_REGEX, '');
  const incompleteIdx = cleaned.toLowerCase().indexOf('```json+a2ui');
  if (incompleteIdx !== -1) {
    cleaned = cleaned.slice(0, incompleteIdx);
  }
  return cleaned.replace(/\n{3,}/g, '\n\n').trim();
}

export function formatChatAsMarkdown(
  messages: ExportableMessage[],
  streamingText = ''
): string {
  const blocks: string[] = [];

  for (const msg of messages) {
    const body = cleanMessageText(msg.text);
    if (!body) continue;
    const roleLabel = msg.sender === 'user' ? 'User' : 'FinSavant';
    const heading = msg.timestamp ? `### ${roleLabel} (${msg.timestamp})` : `### ${roleLabel}`;
    blocks.push(`${heading}\n\n${body}`);
  }

  const cleanedStream = cleanMessageText(streamingText);
  if (cleanedStream) {
    blocks.push(`### FinSavant (streaming)\n\n${cleanedStream}`);
  }

  return blocks.join('\n\n---\n\n');
}
