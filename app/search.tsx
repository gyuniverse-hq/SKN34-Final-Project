import { Stack, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useMemo, useState } from 'react';
import { FlatList, ScrollView, StyleSheet, Text, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { ProductCard } from '@/components/ui/ProductCard';
import { SearchBar } from '@/components/shop/SearchBar';
import { Button } from '@/components/ui/Button';
import { Chip } from '@/components/ui/Chip';
import { Notice } from '@/components/ui/Notice';
import { EmptyState, ErrorState, LoadingState } from '@/components/ui/StateViews';
import { theme } from '@/constants/theme';
import { useDebouncedValue } from '@/hooks/useDebouncedValue';
import { collapseDuplicateCatalogListings } from '@/lib/catalog';
import { orderCatalogProducts } from '@/lib/discovery';
import { useI18n, type TranslationKey } from '@/lib/i18n';
import { useProductDiscoveryOrder, useProducts } from '@/lib/queries';
import { useRecentSearchStore } from '@/store/recentSearchStore';
import {
  parseCategory,
  parseConcerns,
  paramValue,
  parseSearchSource,
  PRODUCT_CATEGORIES,
  productHref,
} from '@/lib/routes';
import type { Product, ProductCategory, SkinConcern } from '@/types';

/** Search results for home search and skin-analysis filters (`q`, `category`, `concerns`, `source`). */
export default function SearchScreen() {
  const params = useLocalSearchParams<{ q?: string; category?: string; concerns?: string; source?: string; collection?: string }>();
  const router = useRouter();
  const { t } = useI18n();
  const source = parseSearchSource(params.source);
  const [query, setQuery] = useState(paramValue(params.q) ?? '');
  const addSearch = useRecentSearchStore((s) => s.add);
  const [category, setCategory] = useState<ProductCategory | undefined>(parseCategory(params.category));
  const [concerns, setConcerns] = useState<SkinConcern[]>(parseConcerns(params.concerns));
  const debouncedQuery = useDebouncedValue(query.trim(), 300);
  const products = useProducts({ q: debouncedQuery || undefined, category, concerns });
  const newArrivals = paramValue(params.collection) === 'new';
  const discoveryOrder = useProductDiscoveryOrder(false, newArrivals);
  const items = useMemo(() => {
    if (!newArrivals) return collapseDuplicateCatalogListings(products.data ?? []);
    const productsById = new Map(products.data?.map(product => [product.id, product]));
    return orderCatalogProducts(discoveryOrder.data?.newArrivals ?? [], productsById).map(entry => entry.product);
  }, [newArrivals, products.data, discoveryOrder.data]);
  const isPending = products.isPending || (newArrivals && discoveryOrder.isPending);
  const error = products.error ?? (newArrivals ? discoveryOrder.error : null);
  const retry = () => {
    void products.refetch();
    if (newArrivals) void discoveryOrder.refetch();
  };

  const renderItem = useCallback(
    ({ item }: { item: Product }) => (
      <ProductCard
        product={item}
        shadeLabel={t('shop.shadeCount', { count: item.shades.length })}
        onPress={() => router.push(productHref(item.id))}
      />
    ),
    [router, t]
  );

  const header = (
    <View style={styles.header}>
      <SearchBar value={query} onChangeText={setQuery} placeholder={t('shop.searchPlaceholder')} onSubmit={() => addSearch(query)} />
      <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={styles.chips}>
        <Chip label={t('shop.all')} selected={!category} onPress={() => setCategory(undefined)} />
        {PRODUCT_CATEGORIES.map((c) => (
          <Chip
            key={c}
            label={t(`shop.cat.${c}` as TranslationKey)}
            selected={category === c}
            onPress={() => setCategory(category === c ? undefined : c)}
          />
        ))}
      </ScrollView>
      {concerns.length > 0 ? (
        <View style={styles.filters}>
          <Text style={styles.filtersLabel}>{t('search.concernFilters')}</Text>
          <View style={styles.filterChips}>
            {concerns.map((c) => (
              <Chip
                key={c}
                label={`${t(`concern.${c}` as TranslationKey)} ×`}
                selected
                onPress={() => setConcerns(concerns.filter((x) => x !== c))}
              />
            ))}
          </View>
        </View>
      ) : null}
      {source === 'skin' ? (
        <Notice body={t('search.skinNotice')}>
          <Button label={t('search.editFilters')} variant="ghost" compact onPress={() => router.back()} style={styles.noticeBtn} />
        </Notice>
      ) : null}
      {!isPending && !error && !!items?.length ? (
        <Text style={styles.count}>{t('search.count', { count: items.length })}</Text>
      ) : null}
    </View>
  );

  const filtered = !!debouncedQuery || !!category || concerns.length > 0;

  return (
    <SafeAreaView style={styles.screen} edges={['bottom']}>
      <Stack.Screen options={{ title: t(newArrivals ? 'discovery.new' : source === 'skin' ? 'search.skinTitle' : 'search.title') }} />
      <FlatList
        data={items ?? []}
        keyExtractor={(item) => item.id}
        numColumns={2}
        renderItem={renderItem}
        ListHeaderComponent={header}
        contentContainerStyle={styles.list}
        keyboardShouldPersistTaps="handled"
        keyboardDismissMode="on-drag"
        ListEmptyComponent={
          isPending ? (
            <LoadingState />
          ) : error ? (
            <ErrorState error={error} onRetry={retry} />
          ) : (
            <EmptyState
              icon={filtered ? 'search-outline' : 'cube-outline'}
              title={filtered ? t('shop.noResults') : t(newArrivals ? 'discovery.newEmpty' : 'shop.emptyCatalog')}
              body={filtered ? t('search.noResultsBody') : newArrivals ? undefined : t('shop.emptyCatalogBody')}
              action={
                filtered ? (
                  <Button
                    label={t('search.clearFilters')}
                    variant="secondary"
                    onPress={() => {
                      setQuery('');
                      setCategory(undefined);
                      setConcerns([]);
                    }}
                  />
                ) : undefined
              }
            />
          )
        }
      />
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: theme.colors.surface },
  list: { paddingHorizontal: 10, paddingBottom: 32 },
  header: { gap: 10, paddingHorizontal: 6, paddingTop: 12 },
  chips: { gap: 8 },
  filters: { gap: 6 },
  filtersLabel: { fontSize: 12, fontWeight: '700', color: theme.colors.inkMuted },
  filterChips: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  noticeBtn: { alignSelf: 'flex-start', paddingHorizontal: 0 },
  count: { fontSize: 12, fontWeight: '700', color: theme.colors.inkMuted, marginTop: 4 },
});
