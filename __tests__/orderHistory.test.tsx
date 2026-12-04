import renderer, { act } from 'react-test-renderer';
import OrdersScreen from '@/app/orders';
import { Button } from '@/components/ui/Button';

const mockGet = jest.fn();
const mockUser = { id: 'owner' };
jest.mock('@/components/ui/Mascot', () => ({ Mascot: () => null }));
jest.mock('@expo/vector-icons/Ionicons', () => 'Ionicons');
jest.mock('expo-router', () => ({ useRouter: () => ({ push: jest.fn() }) }));
jest.mock('@/lib/auth', () => ({ useAuth: () => ({ user: mockUser, ready: true }) }));
jest.mock('@/lib/api', () => ({ apiGet: (...args: unknown[]) => mockGet(...args) }));
jest.mock('@/lib/i18n', () => ({ useI18n: () => ({ t: (key: string) => key, language: 'ko' }) }));
const mockInfinite = jest.fn();
const mockDetail = jest.fn();
jest.mock('@tanstack/react-query', () => ({
  useInfiniteQuery: (...args: unknown[]) => mockInfinite(...args),
  useQuery: (...args: unknown[]) => mockDetail(...args),
}));

test('opens an order detail with the signed-in owner and order id', async () => {
  mockInfinite.mockReturnValue({ isPending: false, isError: false, hasNextPage: false, data: { pages: [{ orders: [
    { orderId: 'one', orderName: 'Lip', amountKRW: 12900, status: 'paid', createdAt: null },
  ] }] } });
  mockDetail.mockReturnValue({ isPending: false, isError: false, data: { amountKRW: 12900, lines: [
    { productId: 'lip', productName: 'Lip', shadeId: 'pink', shadeName: 'Pink', quantity: 1, unitPriceKRW: 12900 },
  ] } });
  let screen!: renderer.ReactTestRenderer;
  await act(async () => { screen = renderer.create(<OrdersScreen />); });
  await act(async () => { screen.root.findByType(Button).props.onPress(); });
  const options = mockDetail.mock.calls.at(-1)![0];
  expect(options.queryKey).toEqual(['order-history-detail', 'owner', 'one']);
  await options.queryFn();
  expect(mockGet).toHaveBeenCalledWith('/api/payments/orders/one/detail', { expectedUserId: 'owner' });
  await act(async () => { screen.unmount(); });
});
