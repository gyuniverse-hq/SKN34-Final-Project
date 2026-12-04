import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useRouter } from 'expo-router';
import { useState } from 'react';
import { ScrollView, StyleSheet, Text, View } from 'react-native';
import { Button } from '@/components/ui/Button';
import { EmptyState, ErrorState, LoadingState } from '@/components/ui/StateViews';
import { theme } from '@/constants/theme';
import { apiGet } from '@/lib/api';
import { useAuth } from '@/lib/auth';
import { formatDate, formatKRW } from '@/lib/format';
import { useI18n, type TranslationKey } from '@/lib/i18n';

interface Order {
  orderId: string; orderName: string; amountKRW: number; status: string;
  createdAt: string | null; paidAt: string | null;
}
interface Page { orders: Order[]; hasMore: boolean }
interface Detail extends Order {
  lines: { productId: string; productName: string; shadeId: string | null; shadeName: string | null; quantity: number; unitPriceKRW: number }[];
}
const statusKeys: Record<string, TranslationKey> = {
  paid: 'orders.paid', preparing: 'orders.preparing', shipped: 'orders.shipped',
  delivered: 'orders.delivered', canceled: 'orders.canceled',
};

export default function OrdersScreen() {
  const { user, ready } = useAuth();
  const router = useRouter();
  const { t, language } = useI18n();
  const [selected, setSelected] = useState<{ owner: string; id: string } | null>(null);
  const owner = user?.id;
  const selectedId = selected && selected.owner === owner ? selected.id : undefined;
  const orders = useInfiniteQuery({
    queryKey: ['order-history', owner], enabled: !!owner,
    initialPageParam: 0,
    queryFn: ({ pageParam }) => apiGet<Page>(`/api/payments/orders?limit=20&offset=${pageParam}`, { expectedUserId: owner }),
    getNextPageParam: (last, pages) => last.hasMore ? pages.reduce((n, page) => n + page.orders.length, 0) : undefined,
  });
  const detail = useQuery({
    queryKey: ['order-history-detail', owner, selectedId], enabled: !!owner && !!selectedId,
    queryFn: () => apiGet<Detail>(`/api/payments/orders/${encodeURIComponent(selectedId!)}/detail`, { expectedUserId: owner }),
  });
  if (!ready) return <LoadingState />;
  if (!owner) return <EmptyState icon="receipt-outline" title={t('orders.login')} action={<Button label={t('my.login')} onPress={() => router.push('/login')} />} />;
  if (orders.isPending) return <LoadingState />;
  if (orders.isError) return <ErrorState error={orders.error} onRetry={() => void orders.refetch()} />;
  const rows = orders.data.pages.flatMap(page => page.orders);
  if (!rows.length) return <EmptyState icon="receipt-outline" title={t('orders.empty')} />;
  return <ScrollView contentContainerStyle={styles.content}>
    {rows.map(order => <View key={order.orderId} style={styles.card}>
      <Text style={styles.title}>{order.orderName}</Text>
      <Text>{order.createdAt ? formatDate(order.createdAt, language) : ''}</Text>
      <Text>{statusKeys[order.status] ? t(statusKeys[order.status]) : order.status} · {formatKRW(order.amountKRW)}</Text>
      <Text selectable>{order.orderId}</Text>
      <Button label={t('orders.detail')} variant="secondary" compact onPress={() => setSelected({ owner, id: order.orderId })} />
      {selectedId === order.orderId && (detail.isPending ? <LoadingState /> : detail.isError ? <ErrorState error={detail.error} onRetry={() => void detail.refetch()} /> : <View style={styles.lines}>
        {detail.data?.lines.map((line, index) => <View key={`${line.productId}-${line.shadeId}-${index}`}>
          <Text>{line.productName}{line.shadeName ? ` · ${line.shadeName}` : ''}</Text>
          <Text>{t('orders.quantity')}: {line.quantity} · {formatKRW(line.unitPriceKRW)}</Text>
        </View>)}
        <Text>{t('orders.amount')}: {formatKRW(detail.data?.amountKRW ?? 0)}</Text>
        <Text>{t('orders.nameNote')}</Text>
      </View>)}
    </View>)}
    {orders.hasNextPage && <Button label={t('orders.more')} loading={orders.isFetchingNextPage} onPress={() => void orders.fetchNextPage()} />}
  </ScrollView>;
}
const styles = StyleSheet.create({
  content: { padding: 20, gap: 12 },
  card: { padding: 16, gap: 8, backgroundColor: theme.colors.card, borderRadius: 12 },
  title: { fontWeight: '700', color: theme.colors.ink },
  lines: { gap: 10, marginTop: 8 },
});
