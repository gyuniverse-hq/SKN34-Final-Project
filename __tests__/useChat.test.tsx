import { createElement } from 'react';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { useChat } from '@/hooks/useChat';
import { apiCreateGuardContext, apiPostChat } from '@/lib/api';
import type { BeautyChatContext } from '@/types';

let mockMutation: (input: unknown) => Promise<unknown>;
jest.mock('@tanstack/react-query', () => ({
  useMutation: (options: { mutationFn: typeof mockMutation }) => {
    mockMutation = options.mutationFn;
    return {};
  },
}));
jest.mock('@/lib/api', () => ({ apiPostChat: jest.fn(), apiCreateGuardContext: jest.fn(),
  ApiError: class extends Error {
    constructor(message: string, status: number, code?: string) {
      super(message);
      Object.assign(this, { status, code });
    }
  },
}));
jest.mock('@/lib/chatIdentity', () => ({ getAnonymousChatId: async () => 'guest-session-test' }));

function Harness({ guardEnabled = false }: { guardEnabled?: boolean }) { useChat({ guardEnabled }); return null; }

it('pins the minted scope before the first text dispatch and reuses it after response loss', async () => {
  let view!: ReactTestRenderer;
  await act(async () => { view = create(createElement(Harness, { guardEnabled: true })); });
  jest.mocked(apiCreateGuardContext).mockClear();
  jest.mocked(apiPostChat).mockReset();
  const reference = { sessionId: 'guard-scope', sessionToken: 's'.repeat(40), version: 0, expiresAt: 1234 };
  jest.mocked(apiCreateGuardContext).mockResolvedValue(reference);
  jest.mocked(apiPostChat).mockRejectedValueOnce(new Error('lost response')).mockResolvedValueOnce({ answer: 'replay', products: [] });
  let pinned: typeof reference | undefined;
  const args = Object.freeze({ message: '합성 질문', locale: 'ko', requestId: 'same-first-request', expectedUserId: null,
    onGuardContext: (ref: typeof reference) => { pinned = ref; return true; } });
  await expect(mockMutation(args)).rejects.toThrow('lost response');
  expect(pinned).toEqual(reference);
  await expect(mockMutation({ ...args, guardContext: pinned })).resolves.toEqual({ answer: 'replay', products: [] });
  expect(apiCreateGuardContext).toHaveBeenCalledTimes(1);
  const bodies = jest.mocked(apiPostChat).mock.calls.map(([body]) => body);
  expect(bodies[0]).toEqual(bodies[1]);
  expect(bodies[0]).toMatchObject({ requestId: args.requestId, guardContext: reference });
  expect(args).not.toHaveProperty('guardContext');
  await act(async () => { view.unmount(); });
});

it('never sends user text when scope binding loses its owner or bootstrap fails', async () => {
  let view!: ReactTestRenderer;
  await act(async () => { view = create(createElement(Harness, { guardEnabled: true })); });
  jest.mocked(apiPostChat).mockReset();
  jest.mocked(apiCreateGuardContext).mockResolvedValue({ sessionId: 'scope', sessionToken: 's'.repeat(40), version: 0, expiresAt: 1234 });
  const args = { message: 'MUST_NOT_DISPATCH', locale: 'ko', requestId: 'fixed', expectedUserId: null,
    onGuardContext: () => false };
  await expect(mockMutation(args)).rejects.toMatchObject({ code: 'chat_owner_changed' });
  jest.mocked(apiCreateGuardContext).mockRejectedValueOnce(new Error('bootstrap unavailable'));
  await expect(mockMutation(args)).rejects.toThrow('bootstrap unavailable');
  expect(apiPostChat).not.toHaveBeenCalled();
  await act(async () => { view.unmount(); });
});

it('preserves the Guard capability and retry request ID without synthesizing product context', async () => {
  let view!: ReactTestRenderer;
  await act(async () => { view = create(createElement(Harness)); });
  const guardContext = { sessionId: 'guard', sessionToken: 's'.repeat(40), version: 2, expiresAt: 1234 };
  const args = { message: '후속 질문', locale: 'ko', requestId: 'same-retry-id', guardContext, expectedUserId: null };
  await mockMutation(args);
  await mockMutation(args);
  expect(apiPostChat).toHaveBeenLastCalledWith({ message: args.message, locale: 'ko',
    requestId: args.requestId, guardContext }, expect.objectContaining({ expectedUserId: null }));
  await act(async () => { view.unmount(); });
});

it('sends style progress alongside product context and preserves the retry UUID', async () => {
  let view!: ReactTestRenderer;
  await act(async () => { view = create(createElement(Harness)); });
  const styleContext = { kind: 'video', lookId: '_video-1', recipeId: 'video:_video-1', recipeVersion: 'v1', currentStep: 1 };
  const args = { message: '다음 단계', locale: 'ko', category: 'style', styleContext, chatContext: context,
    requestId: '20000000-0000-4000-8000-000000000001' };
  await mockMutation(args);
  await mockMutation(args);
  expect(apiPostChat).toHaveBeenLastCalledWith({ message: args.message, locale: 'ko', requestType: 'beauty_consultation',
    chatContext: context, styleContext, requestId: args.requestId }, expect.anything());
  await act(async () => view.unmount());
});

const context: BeautyChatContext = {
  version: 1, issuedAt: 1000, candidateIds: ['p1', 'p2'], scopeIds: ['p1', 'p2'],
  selectedProductId: null,
  filters: { category: 'lip', maxPriceKRW: 20000, fragranceFree: false, moisturizing: true, query: '' },
};

it('preserves legacy chat transport without a category or context', async () => {
  let view!: ReactTestRenderer;
  await act(async () => { view = create(createElement(Harness)); });
  await mockMutation({ message: 'question', locale: 'ko' });
  expect(apiPostChat).toHaveBeenLastCalledWith({ message: 'question', locale: 'ko', requestId: expect.stringMatching(/^[0-9a-f-]{36}$/i) },
    expect.objectContaining({ timeoutMs: 90_000 }));
  await act(async () => { view.unmount(); });
});

it.each(['product', 'ingredient'])('passes structured context only to the explicit beauty route: %s', async (category) => {
  let view!: ReactTestRenderer;
  await act(async () => { view = create(createElement(Harness)); });
  await mockMutation({ message: '두 번째 제품', locale: 'ko', category, chatContext: context });
  expect(apiPostChat).toHaveBeenLastCalledWith({
    message: '두 번째 제품', locale: 'ko', requestType: 'beauty_consultation', chatContext: context,
    requestId: expect.stringMatching(/^[0-9a-f-]{36}$/i),
  }, expect.objectContaining({ timeoutMs: 90_000 }));
  await act(async () => { view.unmount(); });
});

it('passes exact shade selections and screen references without synthesizing a shade', async () => {
  let view!: ReactTestRenderer;
  await act(async () => { view = create(createElement(Harness)); });
  const selected = { ...context, shadeSelections: { p2: 'p2-03' } };
  const screenContext = { screenId: 'chat', productId: 'p2', shadeId: 'p2-03' };
  await mockMutation({ message: '03호 성분', locale: 'ja', category: 'ingredient',
    chatContext: selected, screenContext });
  expect(apiPostChat).toHaveBeenLastCalledWith(expect.objectContaining({
    chatContext: selected, screenContext, requestType: 'beauty_consultation', locale: 'ja',
  }), expect.anything());
  await act(async () => { view.unmount(); });
});
