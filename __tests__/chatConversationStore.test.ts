import type { BeautyChatContext, CompoundConsultation, KnowledgeReply } from '@/types';
import type { ChatRequestSnapshot, ConversationTarget } from '@/types/chatConversation';
import { recentChatMessages, recentStyleMessages, useChatConversationStore } from '@/store/chatConversationStore';

const store = useChatConversationStore.getState;

function request(target: ConversationTarget, message = 'question'): ChatRequestSnapshot {
  const room = store().conversations[target.id].conversation;
  return { automatic: false, revision: room.selection.revision, generation: room.generation, styleRevision: room.styleRevision,
    args: { message, category: room.category, locale: 'ko', requestId: 'request-' + (room.serial + 1),
      expectedUserId: room.userId, styleContext: room.styleContext } };
}

beforeEach(() => {
  useChatConversationStore.setState({ identity: undefined, conversations: {}, latest: {} });
  store().activate('account-A');
});

test('bootstrap reference is pinned immutably to the original retry snapshot and cannot cross owners', () => {
  const id = store().open({ type: 'general' })!;
  const room = store().conversations[id].conversation;
  const snapshot = request(room);
  const ticket = store().beginRequest(room, snapshot)!;
  const reference = { sessionId: 'guard', sessionToken: 's'.repeat(40), version: 0,
    expiresAt: Math.floor(Date.now()/1000)+300 };
  expect(store().bindGuardContext(ticket, reference)).toBe(true);
  const updated = store().conversations[id].conversation;
  expect(updated.snapshots.get(ticket.messageId)?.args.guardContext).toEqual(reference);
  expect(snapshot.args.guardContext).toBeUndefined();
  expect(updated.guardContext).toEqual(reference);
  store().activate('another-owner');
  expect(store().bindGuardContext(ticket, reference)).toBe(false);
  expect(store().conversations).toEqual({});
});

test('Guard terminal keeps domain state and display text but excludes both turns from model history', () => {
  const id = store().open({ type: 'look', kind: 'video', lookId: 'guard-look' })!;
  const target = store().conversations[id].conversation;
  const seed = store().beginRequest(target, request(target, '정상 상품 요청'))!;
  const context: BeautyChatContext = {
    version: 1, issuedAt: 1000, candidateIds: ['kept-product'], scopeIds: ['kept-product'],
    selectedProductId: 'kept-product',
    filters: { category: 'lip', maxPriceKRW: 20000, fragranceFree: false, moisturizing: true, query: '' },
  };
  store().completeRequest(seed, { answer: '정상 상품 결과', products: [], chatContext: context }, '정상 상품 요청');
  const ticket = store().beginRequest(target, request(target, 'DISPLAY_ONLY_INPUT'))!;
  const before = store().conversations[id].conversation;
  const guardContext = { sessionId: 'guard-session', sessionToken: 's'.repeat(40), version: 1,
    expiresAt: Math.floor(Date.now() / 1000) + 300 };
  store().completeRequest(ticket, { answer: '안전 안내', products: [], guardContext,
    inputGuard: { decision: 'SAFETY_GUIDE', contextEligible: false } }, 'DISPLAY_ONLY_INPUT');
  const after = store().conversations[id];
  expect(after.conversation.styleContext).toEqual(before.styleContext);
  expect(after.conversation.styleConditions).toEqual(before.styleConditions);
  expect(after.conversation.beautyContext).toEqual(before.beautyContext);
  expect(after.conversation.selection).toEqual(before.selection);
  expect(after.conversation.guardContext).toEqual(guardContext);
  expect(after.messages.slice(-2).map((m) => m.text)).toEqual(['DISPLAY_ONLY_INPUT', '안전 안내']);
  expect(recentChatMessages(after.messages, target.ownerKey, target.generation).map((m) => m.text))
    .toEqual(['정상 상품 요청', '정상 상품 결과']);
  expect(recentStyleMessages(after.messages, target.ownerKey, target.generation)).toEqual([]);
  expect(after.view.pending).toBe(false);
});

test('Guard failure preserves scope and domain state until an explicit new room is opened', () => {
  const id = store().open({ type: 'look', kind: 'video', lookId: 'guard-look' })!;
  const target = store().conversations[id].conversation;
  const ticket = store().beginRequest(target, request(target))!;
  store().failRequest(ticket, 'chat.guard.restart', true, false, false, true);
  const failed = store().conversations[id];
  expect(failed.conversation.guardUnavailable).toBe(true);
  expect(failed.conversation.styleContext).toEqual(target.styleContext);
  expect(failed.conversation.generation).toBe(target.generation);
  expect(store().beginRequest(failed.conversation, request(failed.conversation))).toBeUndefined();
  const freshId = store().open({ type: 'look', kind: 'video', lookId: 'guard-look' }, true)!;
  expect(freshId).not.toBe(id);
  expect(store().conversations[freshId].conversation.guardContext).toBeUndefined();
  expect(store().conversations[freshId].conversation.guardUnavailable).toBe(false);
});

test('expired Guard context never silently becomes a fresh request', () => {
  const id = store().open({ type: 'general' })!;
  const target = store().conversations[id].conversation;
  const ticket = store().beginRequest(target, request(target))!;
  store().completeRequest(ticket, { answer: '확인', products: [],
    guardContext: { sessionId: 'old-guard', sessionToken: 's'.repeat(40), version: 1, expiresAt: 1 } }, 'question');
  const expired = store().conversations[id].conversation;
  expect(store().beginRequest(expired, request(expired))).toBeUndefined();
  const after = store().conversations[id].conversation;
  expect(after.guardContext?.sessionId).toBe('old-guard');
  expect(after.notice).toBe('chat.guard.restart');
});

test('keeps namespaced subjects separate and resumes earlier IDs without deleting newer records', () => {
  const general = store().open({ type: 'general' })!;
  const look = store().open({ type: 'look', kind: 'video', lookId: 'same-id' })!;
  const catalog = store().open({ type: 'look', kind: 'catalog', lookId: 'same-id' })!;
  const product = store().open({ type: 'product', productId: 'same-id', shadeId: '03' })!;
  const next = store().open({ type: 'general' }, true)!;
  expect(new Set([general, look, catalog, product, next, 'same-id']).size).toBe(6);
  expect(store().open({ type: 'product', productId: 'same-id', shadeId: '05' })).toBe(product);
  expect(store().conversations[product].view.linkedProduct?.shadeId).toBe('05');
  expect(store().resume(general)).toBe(true);
  expect(store().open({ type: 'general' })).toBe(general);
  expect(store().conversations[next]).toBeDefined();
});

test('clears all rooms, sessions and drafts on owner change and rejects stale updates', () => {
  const id = store().open({ type: 'general' })!;
  const room = store().conversations[id].conversation;
  store().setDraft(room, 'private draft');
  const ticket = store().beginRequest(room, request(room, 'private question'))!;
  store().activate('account-A');
  expect(store().conversations[id].view.draft).toBe('private draft');
  store().activate(null);
  store().completeRequest(ticket, { answer: 'late reply', products: [] }, 'private question');
  expect(store().resume(id)).toBe(false);
  expect(store().conversations).toEqual({});
  store().activate('account-A');
  expect(store().open({ type: 'general' })).not.toBe(id);
});

test('memory changes invalidate local context and late responses in every owned room', () => {
  const product = store().open({ type: 'product', productId: 'p1', shadeId: 's1' })!;
  const look = store().open({ type: 'look', kind: 'video', lookId: 'look1' })!;
  const a = store().conversations[product].conversation;
  const b = store().conversations[look].conversation;
  const first = store().beginRequest(a, request(a))!;
  const second = store().beginRequest(b, request(b))!;
  store().invalidateMemoryContext(a.ownerKey);
  store().completeRequest(first, { answer: 'stale product reply', products: [] }, 'question');
  store().completeRequest(second, { answer: 'stale look reply', products: [] }, 'question');
  expect(store().conversations[product].conversation.entryProduct).toBeUndefined();
  expect(store().conversations[look].conversation.styleContext).toBeUndefined();
  expect(store().conversations[product].view.pending).toBe(false);
  expect(store().conversations[look].view.pending).toBe(false);
  expect(store().conversations[product].messages.some((message) => message.text === 'stale product reply')).toBe(false);
  expect(store().conversations[look].messages.some((message) => message.text === 'stale look reply')).toBe(false);
});

test('a fresh app store has no saved chat or pending request to restore', () => {
  const id = store().open({ type: 'general' })!;
  const room = store().conversations[id].conversation;
  store().beginRequest(room, request(room, 'memory-only transcript'));

  jest.isolateModules(() => {
    const { useChatConversationStore: freshStore } =
      jest.requireActual<typeof import('@/store/chatConversationStore')>('@/store/chatConversationStore');
    expect(freshStore.getState().identity).toBeUndefined();
    expect(freshStore.getState().conversations).toEqual({});
    expect(freshStore.getState().resume(id)).toBe(false);
  });
  expect(store().conversations[id].view.pending).toBe(true);
});

test('first requests survive repeated observations of the same account memory policy', () => {
  const firstId = store().open({ type: 'general' })!;
  const first = store().conversations[firstId].conversation;
  const firstTicket = store().beginRequest(first, request(first))!;
  store().observeMemoryPolicy(first.ownerKey, { enabled: false, version: 2 });
  store().completeRequest(firstTicket, { answer: 'first reply', products: [] }, 'question');
  expect(store().conversations[firstId].messages.at(-1)?.text).toBe('first reply');

  const secondId = store().open({ type: 'general' }, true)!;
  const second = store().conversations[secondId].conversation;
  const secondTicket = store().beginRequest(second, request(second))!;
  store().observeMemoryPolicy(second.ownerKey, { enabled: false, version: 2 });
  store().observeMemoryPolicy(second.ownerKey, { enabled: true, version: 1 });
  store().completeRequest(secondTicket, { answer: 'second reply', products: [] }, 'question');
  expect(store().conversations[secondId].messages.at(-1)?.text).toBe('second reply');

  store().observeMemoryPolicy(second.ownerKey, { enabled: true, version: 3 });
  expect(store().conversations[secondId].view.generation).toBe(second.generation + 1);
  store().activate('account-B');
  store().observeMemoryPolicy(second.ownerKey, { enabled: true, version: 4 });
  expect(store().memoryPolicyVersion).toBeUndefined();
});

test('notifies subscribers atomically without mutating previous records or retry snapshots', () => {
  const id = store().open({ type: 'general' })!;
  const target = store().conversations[id].conversation;
  const before = store().conversations[id];
  Object.freeze(before.conversation);
  Object.freeze(before.messages);
  Object.freeze(before.conversation.selection);
  Object.freeze(before.conversation.selection.shades);
  Object.freeze(before.conversation.selection.changed);
  const changed = jest.fn();
  const unsubscribe = useChatConversationStore.subscribe(changed);
  store().setDraft(target, 'question');
  store().setCategory(target, 'ingredient');
  expect(changed).toHaveBeenCalledTimes(2);
  expect(before.view.draft).toBe('');
  expect(before.conversation.category).toBeUndefined();
  const ready = store().conversations[id];
  const snapshot = request(target);
  const ticket = store().beginRequest(target, snapshot)!;
  expect(changed).toHaveBeenCalledTimes(3);
  expect(ready.messages).toEqual([]);
  expect(ready.conversation.snapshots.size).toBe(0);
  const pending = store().conversations[id];
  store().failRequest(ticket, 'chat.ui.error', false, false);
  expect(changed).toHaveBeenCalledTimes(4);
  expect(pending.view.pending).toBe(true);
  expect(pending.messages[0].failed).toBeUndefined();
  expect(store().conversations[id].messages[0].retryable).toBe(true);
  const retry = store().beginRequest(target, snapshot, ticket.messageId)!;
  expect(retry.requestId).toBe(ticket.requestId);
  expect(retry.attempt).not.toBe(ticket.attempt);
  const retrying = store().conversations[id];
  store().completeRequest(ticket, { answer: 'stale attempt', products: [] }, 'question');
  store().failRequest(ticket, 'chat.ui.error', false, false);
  expect(store().conversations[id]).toBe(retrying);
  store().completeRequest(retry, { answer: 'answer', products: [] }, 'question');
  expect(changed).toHaveBeenCalledTimes(6);
  expect(retrying.conversation.snapshots.get(ticket.messageId)).toBe(snapshot);
  expect(retrying.messages).toHaveLength(1);
  expect(store().conversations[id].messages.map((message) => message.text)).toEqual(['question', 'answer']);
  expect(store().conversations[id].view.pending).toBe(false);
  unsubscribe();
});

test('isolates concurrent requests and validates ownership across logout and same-account login', () => {
  const a = store().open({ type: 'product', productId: 'a', shadeId: 'a-1' })!;
  const b = store().open({ type: 'look', kind: 'video', lookId: 'b' })!;
  const targetA = store().conversations[a].conversation;
  const targetB = store().conversations[b].conversation;
  const oldB = store().conversations[b];
  store().setDraft(targetA, 'unsent');
  store().setCategory(targetA, 'ingredient');
  expect(store().conversations[b]).toBe(oldB);
  const ta = store().beginRequest(targetA, request(targetA))!;
  const tb = store().beginRequest(targetB, request(targetB))!;
  expect(ta).toBeDefined();
  expect(tb).toBeDefined();
  expect(store().beginRequest(targetA, request(targetA))).toBeUndefined();
  store().resume(b);
  store().completeRequest(ta, { answer: 'only A', products: [] }, 'question');
  expect(store().conversations[b].view.pending).toBe(true);
  expect(store().conversations[b].messages).toHaveLength(1);
  expect(store().conversations[a].messages.at(-1)?.text).toBe('only A');
  store().resume(a);
  expect(store().conversations[a].view).toMatchObject({ draft: 'unsent', category: 'ingredient', linkedProduct: { shadeId: 'a-1' } });
  const before = store();
  const wrongOwner = { id: a, ownerKey: 'not-the-owner' };
  store().setDraft(wrongOwner, 'corruption');
  store().setCategory(wrongOwner, 'style');
  store().resetSession(wrongOwner, 'chat.session.expired');
  expect(store()).toBe(before);
  store().activate(null);
  store().activate('account-A');
  const replacement = store().open({ type: 'look', kind: 'video', lookId: 'b' })!;
  store().completeRequest(tb, { answer: 'old account reply', products: [] }, 'question');
  store().failRequest(tb, 'chat.ui.error', false, false);
  expect(store().conversations[replacement].messages).toEqual([]);
});

test('session reset rejects old completion and keeps its earlier snapshot immutable', () => {
  const id = store().open({ type: 'general' })!;
  const target = store().conversations[id].conversation;
  const ticket = store().beginRequest(target, request(target))!;
  const before = store().conversations[id];
  store().resetSession(target, 'chat.session.expired');
  expect(before.conversation.generation).toBe(0);
  expect(before.conversation.snapshots.size).toBe(1);
  expect(before.view.pending).toBe(true);
  const reset = store().conversations[id];
  store().completeRequest(ticket, { answer: 'expired', products: [] }, 'question');
  expect(store().conversations[id]).toBe(reset);
  expect(reset.conversation.snapshots.size).toBe(0);
  expect(reset.view.pending).toBe(false);
});

test('selection, shades and server session reconcile immutably while another request is in flight', () => {
  const id = store().open({ type: 'general' })!;
  const target = store().conversations[id].conversation;
  const context: BeautyChatContext = {
    version: 1, issuedAt: 1000, candidateIds: ['a', 'b'], scopeIds: ['a', 'b'], selectedProductId: null,
    filters: { category: 'lip', maxPriceKRW: 20000, fragranceFree: false, moisturizing: true, query: '' },
    session: { sessionId: 'session', sessionToken: 'test-capability', resultSetId: 'results',
      stateVersion: 1, expiresAt: Math.floor(Date.now() / 1000) + 300 },
  };
  const ticket = store().beginRequest(target, request(target))!;
  store().completeRequest(ticket, { answer: 'products', products: [], chatContext: context }, 'question');
  const answer = store().conversations[id].messages[1];
  const beforeSelection = store().conversations[id];
  Object.freeze(beforeSelection.conversation.beautyContext);
  Object.freeze(beforeSelection.conversation.selection.shades);
  store().selectProduct(target, 'b', answer);
  const selected = store().conversations[id];
  expect(beforeSelection.view.chosenProductId).toBeNull();
  expect(selected.view.chosenProductId).toBe('b');
  expect(selected.conversation.beautyContext?.session).toEqual(context.session);
  const next = store().beginRequest(target, request(target, 'details'))!;
  const pending = store().conversations[id];
  store().selectShade(target, 'b', 'b-2', answer);
  expect(pending.conversation.selection.shades).toEqual({});
  store().completeRequest(next, { answer: 'details', products: [], chatContext: {
    ...context, shadeSelections: { b: 'b-1' }, session: { ...context.session!, stateVersion: 2 },
  } }, 'details');
  const current = store().conversations[id];
  expect(current.view.chosenProductId).toBe('b');
  expect(current.view.selectedShades).toEqual({ b: 'b-2' });
  expect(current.conversation.beautyContext?.candidateIds).toEqual(['a', 'b']);
  expect(current.conversation.beautyContext?.session?.stateVersion).toBe(2);
  expect(pending.conversation.beautyContext?.session?.stateVersion).toBe(1);
  expect(beforeSelection.messages[1].chatContext?.session).toBeUndefined();
});


test('G3 selects bounded Unicode pairs without mixing owners or incomplete turns', () => {
  const pair = (n: number, text = '😀'.repeat(1000)) => [
    { id: `u${n}`, role: 'user' as const, text, ownerKey: 'a', generation: 1 },
    { id: `a${n}`, role: 'assistant' as const, text, ownerKey: 'a', generation: 1 },
  ];
  const messages = Array.from({ length: 5 }, (_, i) => pair(i)).flat();
  expect(recentChatMessages(messages, 'a', 1)).toHaveLength(8);
  expect(recentChatMessages(messages, 'a', 1)[0].id).toBe('u1');
  expect(recentChatMessages(messages, 'b', 1)).toEqual([]);
  expect(recentChatMessages(messages, 'a', 2)).toEqual([]);
  expect(recentChatMessages(pair(0, '😀'.repeat(1001)), 'a', 1)).toEqual([]);
  const failed = pair(0).map((m) => ({ ...m, failed: true }));
  expect(recentChatMessages(failed, 'a', 1)).toEqual([]);
});

test('look search keeps earlier conditions in the same room across later refinements', () => {
  const messages = Array.from({ length: 9 }, (_, i) => [
    { id: `u${i}`, role: 'user' as const, text: `condition ${i}`, ownerKey: 'a', generation: 1 },
    { id: `a${i}`, role: 'assistant' as const, text: 'results', styleCandidates: [], ownerKey: 'a', generation: 1 },
  ]).flat();
  const history = recentStyleMessages(messages, 'a', 1);
  expect(history.map((item) => item.text).join('\n')).toContain('condition 0');
  expect(history.map((item) => item.text).join('\n')).toContain('condition 8');
  expect(recentStyleMessages(messages, 'b', 1)).toEqual([]);
  expect(recentStyleMessages(messages, 'a', 2)).toEqual([]);
});

test('a late look result does not replace a category chosen during the request', () => {
  const id = store().open({ type: 'general' })!;
  const target = store().conversations[id].conversation;
  const ticket = store().beginRequest(target, request(target))!;
  store().setCategory(target, 'product');
  store().completeRequest(ticket, { answer: 'look', products: [], styleCandidates: [
    { kind: 'video', lookId: 'a', title: 'Look', tags: [] },
  ] }, 'question');
  expect(store().conversations[id].conversation.category).toBe('product');
});

test('G3 retries the original history snapshot and clarification conflict only clears pending', () => {
  const id = store().open({ type: 'general' })!;
  const room = store().conversations[id].conversation;
  const snapshot = request(room, '03호');
  snapshot.args.recentMessages = [{ id: 'old', role: 'user', text: '향료 있어?' }];
  snapshot.args.clarificationId = 'question-id';
  const ticket = store().beginRequest(room, snapshot)!;
  store().failRequest(ticket, 'chat.ui.error', false, false);
  const changed = request(room, 'changed');
  changed.args.recentMessages = [{ id: 'new', role: 'user', text: 'new context' }];
  const retry = store().beginRequest(room, changed, ticket.messageId)!;
  expect(store().conversations[id].conversation.snapshots.get(ticket.messageId)?.args).toEqual(snapshot.args);
  const generation = store().conversations[id].conversation.generation;
  store().failRequest(retry, 'chat.session.conflict', false, false, true);
  expect(store().conversations[id].conversation.generation).toBe(generation);
  expect(store().conversations[id].conversation.snapshots.size).toBe(0);
  expect(store().conversations[id].messages.at(-1)?.retryable).toBe(false);
});


test.each(['product', 'shade'] as const)('G3 does not resurrect dismissed pending after %s selection', (kind) => {
  const id = store().open({ type: 'general' })!;
  const target = store().conversations[id].conversation;
  const context: BeautyChatContext = {
    version: 1, issuedAt: 1000, candidateIds: ['a', 'b'], scopeIds: ['a', 'b'], selectedProductId: 'a',
    filters: { category: 'lip', maxPriceKRW: null, fragranceFree: false, moisturizing: false, query: '' },
    session: { sessionId: 's', sessionToken: 'token', resultSetId: 'r', stateVersion: 2, expiresAt: Date.now() / 1000 + 300 },
  };
  const pending = { id: 'q', missingSlot: 'shade' as const, productId: 'a', resultSetId: 'r',
    createdRequestId: 'r1', createdStateVersion: 2, expiresAt: context.session!.expiresAt, ingredientConditions: [] };
  const first = store().beginRequest(target, request(target))!;
  store().completeRequest(first, { answer: '호수?', products: [], chatContext: context, sessionStatus: 'stored', pendingClarification: pending }, 'question');
  const card = store().conversations[id].messages[1];
  const waiting = store().beginRequest(target, request(target, '설명'))!;
  if (kind === 'product') store().selectProduct(target, 'b', card);
  else store().selectShade(target, 'a', 'a-03', card);
  store().completeRequest(waiting, { answer: 'late', products: [], chatContext: context, sessionStatus: 'unchanged', pendingClarification: pending }, '설명');
  expect(store().conversations[id].conversation.pendingClarification).toBeUndefined();
  expect(store().conversations[id].view.chosenProductId).toBe(kind === 'product' ? 'b' : 'a');
  if (kind === 'shade') expect(store().conversations[id].view.selectedShades.a).toBe('a-03');
  const explanation = store().beginRequest(target, request(target, '일반 설명'))!;
  store().completeRequest(explanation, { answer: 'general', products: [], sessionStatus: 'unchanged', pendingClarification: pending }, '일반 설명');
  expect(store().conversations[id].conversation.pendingClarification).toBeUndefined();
});

test('keeps the same compound display for a live reply and a restored server turn', () => {
  const id = store().open({ type: 'general' })!;
  const target = store().conversations[id].conversation;
  store().bindServerRoom(target, 'server', 1);
  const compound: CompoundConsultation = {
    planVersion: 2, goal: { goals: ['pores'], excludedIngredients: [], unsupportedConditions: [],
      wantsKnowledge: true, wantsProducts: true, fragranceFree: false },
    options: [{ candidate: { rank: 9, productId: 'p', optionId: 'non-shade', optionName: '50 ml',
      productName: 'Care', brand: 'B', hasShades: false, dataVersion: 'v4', ingredientCodes: [] }, outcome: 'unknown' }],
    batches: [{ productIds: ['p'], reason: 'lookup_failed' }], limitations: [],
  };
  const ticket = store().beginRequest(target, request(target))!;
  store().completeRequest(ticket, { answer: '관리 안내', products: [], compound }, 'question');
  expect(store().conversations[id].messages.at(-1)?.compound).toEqual(compound);
  store().restoreServerRoom(target, { conversationId: 'server', conversationVersion: 3, subject: { type: 'general' },
    context: {}, messages: [{ id: 'persisted', role: 'assistant', createdAt: '2026-11-26', text: '관리 안내',
      displayPayload: { products: [], compound } }] }, target.generation, true);
  expect(store().conversations[id].messages.at(-1)).toMatchObject({ id: 'persisted', compound });
});

test('keeps optional knowledge citations with their assistant reply', () => {
  const id = store().open({ type: 'general' })!;
  const room = store().conversations[id].conversation;
  const ticket = store().beginRequest(room, request(room, 'how do I cover redness?'))!;
  const knowledge: KnowledgeReply = {
    status: 'answered', claims: [{ claim: 'A grounded answer', citations: ['E1'] }],
    evidence: [{ id: 'E1', documentId: 8, chunkId: 'c', title: 'Source',
      sourceFileId: 3, sourceVersion: 'v1', blockOrder: 7, startUtf16: 1, endUtf16: 12,
      sourceLocator: {}, quote: 'source text', relevance: 'essential' }],
    findings: [], limitations: '',
  };
  store().completeRequest(ticket, { answer: 'A grounded answer [E1]', products: [], knowledge }, 'question');
  expect(store().conversations[id].messages.at(-1)?.knowledge).toEqual(knowledge);
});

test('G4 keeps option results with their original message and ignores late owner responses', () => {
  const id = store().open({ type: 'general' })!;
  const target = store().conversations[id].conversation;
  const ticket = store().beginRequest(target, request(target))!;
  const optionSearch: NonNullable<import('@/types').ChatResponse['optionSearch']> = {
    schemaVersion: 1, status: 'PARTIAL', items: [], products: [], excludedCount: 0, omittedCount: 0,
    checkedScope: { candidateProducts: 1, candidateOptions: 1, checkedOptions: 0, unidentifiedOptions: 0, exhaustive: false, stoppedReason: 'TIMEOUT', errors: 0 },
  };
  store().completeRequest(ticket, { answer: 'Partial search', products: [], optionSearch }, 'question');
  expect(store().conversations[id].messages.at(-1)?.optionSearch).toEqual(optionSearch);
  const late = store().beginRequest(store().conversations[id].conversation, request(target))!;
  store().activate('account-B');
  store().completeRequest(late, { answer: 'late', products: [], optionSearch }, 'question');
  expect(store().conversations).toEqual({});
});


test('keeps N02 option selections and original batch scopes on reply and server restoration', () => {
  const id = store().open({ type: 'general' })!;
  const target = store().conversations[id].conversation;
  store().bindServerRoom(target, 'server', 1);
  const ownedLookOptions = { selections: [{ productId: 'p', shadeId: null, optionId: 'sale', productName: 'P', brand: 'B', shadeName: 'S' }], batches: [], failedProductIds: ['failed'] };
  const ticket = store().beginRequest(target, request(target))!;
  store().completeRequest(ticket, { answer: '추천', products: [], ownedLookOptions }, 'question');
  expect(store().conversations[id].messages.at(-1)?.ownedLookOptions).toEqual(ownedLookOptions);
  store().restoreServerRoom(target, { conversationId: 'server', conversationVersion: 3, subject: { type: 'general' },
    context: {}, messages: [{ id: 'persisted', role: 'assistant', createdAt: '2026-11-26', text: '추천',
      displayPayload: { products: [], ownedLookOptions } }] }, target.generation, true);
  expect(store().conversations[id].messages.at(-1)?.ownedLookOptions).toEqual(ownedLookOptions);
});


test('switches sale options in the same product room and clears option on legacy entry', () => {
  const id = store().open({ type: 'product', productId: 'same-product', optionId: 'sale-a' })!;
  expect(store().conversations[id].view.linkedProduct?.optionId).toBe('sale-a');
  expect(store().open({ type: 'product', productId: 'same-product', optionId: 'sale-b' })).toBe(id);
  expect(store().conversations[id].view.linkedProduct?.optionId).toBe('sale-b');
  store().open({ type: 'product', productId: 'same-product' });
  expect(store().conversations[id].view.linkedProduct?.optionId).toBeUndefined();
});

test('confirmed cancellation fences late replies and keeps the replacement request', () => {
  const id = store().open({ type: 'general' })!;
  let room = store().conversations[id].conversation;
  store().bindServerRoom(room, 'server-room', 0);
  room = store().conversations[id].conversation;
  const old = store().beginRequest(room, request(room))!;
  room = store().conversations[id].conversation;
  const recovery = store().beginRequestRecovery(room, old.requestId, old)!;
  expect(store().completeRequest(old, { answer: 'late', products: [] }, 'question')).toBe(false);
  expect(store().beginRequest(room, request(room))).toBeUndefined();
  expect(store().confirmCancellation(recovery, 0)).toBe(true);
  room = store().conversations[id].conversation;
  const next = store().beginRequest(room, request(room, 'replacement'))!;
  expect(next.requestId).not.toBe(old.requestId);
  expect(store().conversations[id].view.notice).toBeUndefined();
  store().failRequest(old, 'chat.ui.error', false, false);
  expect(store().conversations[id].conversation.request).toBe(next.requestId);
  expect(store().completeRequest(old, { answer: 'late', products: [] }, 'question')).toBe(false);
  expect(store().confirmCancellation(recovery, 0)).toBe(false);
  const consultation={status:'completed' as const,hasPendingInput:false,displaySelectionRequired:false,displayChoices:[]};
  expect(store().completeRequest(next,{answer:'replacement',products:[],consultation},'replacement')).toBe(true);
  expect(store().completeRequest(old,{answer:'late summary',products:[],consultation:{...consultation,status:'failed'}},'question')).toBe(false);
  expect(store().conversations[id].messages.at(-1)?.consultation).toEqual(consultation);
});

test('restores grouped consultation state and sale options without an independent-search warning', () => {
  const id=store().open({type:'general'})!;
  const target=store().conversations[id].conversation;
  store().bindServerRoom(target,'saved',0);
  const consultation={status:'completed' as const,hasPendingInput:false,displaySelectionRequired:false,
    displayChoices:[{taskId:'task-a',label:'토너'},{taskId:'task-b',label:'크림'}],selectedTaskId:'task-b'};
  const ownedLookOptions={selections:[{productId:'p',shadeId:null,optionId:'sale-b',productName:'P',brand:'B',shadeName:'S'}],batches:[],failedProductIds:[]};
  const ticket=store().beginRequest(target,request(target))!;
  store().completeRequest(ticket,{answer:'크림',products:[],consultation,ownedLookOptions},'question');
  expect(store().conversations[id].messages.at(-1)?.consultation).toEqual(consultation);
  const current=store().conversations[id].conversation;
  store().restoreServerRoom(current,{conversationId:'saved',conversationVersion:1,subject:{type:'general'},context:{},
    messages:[{id:'answer',role:'assistant',createdAt:'2026-11-28',text:'크림',displayPayload:{consultation,ownedLookOptions,products:[{id:'p',brand:'B',name:'P',category:'skincare'}]}}]},current.generation,true);
  expect(store().conversations[id].messages[0].ownedLookOptions?.selections[0].optionId).toBe('sale-b');
  expect(store().conversations[id].messages[0].consultation).toEqual(consultation);
  expect(store().conversations[id].view.notice).toBeUndefined();
});
