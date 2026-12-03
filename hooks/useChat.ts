import { useMutation } from '@tanstack/react-query';
import { uuid } from 'expo';
import { ApiError, apiCreateGuardContext, apiPostChat } from '@/lib/api';
import type { ChatRequestSnapshot } from '@/types/chatConversation';
import type { RecentChatMessage, BeautyChatContext, ChatResponse, ChatScreenContext, ChatStyleCandidate, ChatStyleContext, ChatStyleCondition } from '@/types';

type ChatLocale = 'en' | 'ko' | 'ja' | 'zh';
const CHAT_TIMEOUT_MS = 90_000;

export function useChat({ guardEnabled = false }: { guardEnabled?: boolean } = {}) {
  const mutation = useMutation({
    retry: false,
    mutationFn: async ({ message, locale, category, chatContext, screenContext, styleContext, styleSearch, excludedStyle, previousStyleCandidates, previousStyleSelection, styleConditions, styleCompare, requestId, expectedUserId, generalMakeup, recentMessages, clarificationId, conversationId, expectedConversationVersion, guardContext, guardReplacement, onGuardContext }: {
      message: string; locale: ChatLocale; category?: 'product' | 'ingredient' | 'style';
      chatContext?: BeautyChatContext;
      screenContext?: ChatScreenContext;
      styleContext?: ChatStyleContext;
      styleSearch?: boolean;
      excludedStyle?: Pick<ChatStyleCandidate, 'kind' | 'lookId'>;
      previousStyleCandidates?: Pick<ChatStyleCandidate, 'kind' | 'lookId'>[];
      previousStyleSelection?: Pick<ChatStyleCandidate, 'kind' | 'lookId'>;
      styleConditions?: ChatStyleCondition[];
      styleCompare?: boolean;
      requestId?: string;
      expectedUserId?: string | null;
      generalMakeup?: boolean;
      recentMessages?: RecentChatMessage[];
      clarificationId?: string;
      conversationId?: string;
      expectedConversationVersion?: number;
      guardContext?: ChatResponse['guardContext'];
      guardReplacement?: ChatRequestSnapshot['args']['guardReplacement'];
      onGuardContext?: (reference: NonNullable<ChatResponse['guardContext']>) => boolean;
    }) => {
      const started = Date.now();
      if (guardEnabled && !conversationId && !guardContext) {
        if (expectedUserId === undefined || !onGuardContext || !requestId) {
          throw new ApiError('Guard snapshot owner and request ID required', 0, 'guard_context_required');
        }
        guardContext = await apiCreateGuardContext({ expectedUserId, timeoutMs: CHAT_TIMEOUT_MS });
        if (!onGuardContext(guardContext)) {
          throw new ApiError('Guard request owner changed', 0, 'chat_owner_changed');
        }
      }
      const remaining = CHAT_TIMEOUT_MS - (Date.now() - started);
      if (remaining <= 0) throw new ApiError('Guard initialization timed out', 0, 'guard_bootstrap_timeout');
      return apiPostChat<ChatResponse>(
        {
          ...(guardContext ? { guardContext } : {}),
          ...(guardContext && guardReplacement ? { guardReplacement } : {}),
          ...(recentMessages?.length ? { recentMessages } : {}),
          ...(clarificationId ? { clarificationId } : {}),
          message, locale, requestId: requestId ?? uuid.v4(),
          ...(conversationId ? { conversationId, expectedConversationVersion, structuredMemory: true } : {}),
          ...(styleSearch ? { styleSearch: true } : {}),
          ...(excludedStyle ? { excludedStyle } : {}),
          ...(previousStyleCandidates?.length ? { previousStyleCandidates } : {}),
          ...(previousStyleSelection ? { previousStyleSelection } : {}),
          ...(styleConditions ? { styleConditions } : {}),
          ...(styleCompare ? { styleCompare: true } : {}),
          ...(generalMakeup ? { generalMakeup: true } : {}),
          ...(category || (!generalMakeup && chatContext) || screenContext || styleContext || styleSearch
            ? { requestType: styleSearch || (category === 'style' && !chatContext) ? 'style_consultation' : 'beauty_consultation' }
            : {}),
          ...(styleContext ? { styleContext } : {}),
          ...(chatContext ? { chatContext } : {}),
          ...(screenContext ? { screenContext } : {}),
        },
        {
          timeoutMs: guardEnabled ? remaining : CHAT_TIMEOUT_MS,
          expectedUserId,
        }
      );
    },
  });
  return { ...mutation, guardEnabled };
}
