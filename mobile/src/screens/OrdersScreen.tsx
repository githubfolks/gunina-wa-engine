import React, { useCallback, useEffect, useState } from "react";
import {
  ActivityIndicator,
  FlatList,
  RefreshControl,
  StyleSheet,
  Text,
  View,
} from "react-native";

import { apiClient } from "../api/client";
import { useAuth } from "../context/AuthContext";
import type { OrderItemSummary } from "../types/api";

export const OrdersScreen: React.FC = () => {
  const { accessToken } = useAuth();
  const [orders, setOrders] = useState<OrderItemSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadOrders = useCallback(async () => {
    if (!accessToken) return;
    setError(null);
    try {
      const data = await apiClient.listOrders(accessToken);
      setOrders(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load orders");
    } finally {
      setLoading(false);
    }
  }, [accessToken]);

  useEffect(() => {
    void loadOrders();
  }, [loadOrders]);

  if (loading) {
    return (
      <View style={styles.center}>
        <ActivityIndicator size="large" />
      </View>
    );
  }

  return (
    <View style={styles.container}>
      {error ? <Text style={styles.error}>{error}</Text> : null}
      <FlatList
        data={orders}
        keyExtractor={(item) => item.id}
        refreshControl={<RefreshControl refreshing={loading} onRefresh={loadOrders} />}
        ListEmptyComponent={<Text style={styles.empty}>No orders yet.</Text>}
        renderItem={({ item }) => (
          <View style={styles.card}>
            <View style={styles.row}>
              <Text style={styles.ref}>{item.order_reference}</Text>
              <Text style={styles.amount}>Rs.{item.total_amount}</Text>
            </View>
            <View style={styles.badges}>
              <Text style={styles.badge}>Status: {item.status}</Text>
              <Text style={styles.badge}>Tally: {item.erp_sync_status}</Text>
              {item.is_stale_erp_snapshot ? (
                <Text style={styles.staleBadge}>Stale ERP Snapshot</Text>
              ) : null}
            </View>
            {item.tally_voucher_id ? (
              <Text style={styles.voucher}>Tally Voucher: {item.tally_voucher_id}</Text>
            ) : null}
          </View>
        )}
      />
    </View>
  );
};

const styles = StyleSheet.create({
  container: { flex: 1, padding: 16, backgroundColor: "#F8FAFC" },
  center: { flex: 1, justifyContent: "center", alignItems: "center" },
  error: { color: "#DC2626", marginBottom: 12 },
  empty: { textAlign: "center", color: "#64748B", marginTop: 40, fontSize: 15 },
  card: {
    backgroundColor: "#FFFFFF",
    borderRadius: 10,
    padding: 16,
    marginBottom: 12,
    borderWidth: 1,
    borderColor: "#E2E8F0",
  },
  row: { flexDirection: "row", justifyContent: "space-between", marginBottom: 8 },
  ref: { fontSize: 15, fontWeight: "700", color: "#0F172A" },
  amount: { fontSize: 15, fontWeight: "700", color: "#1E293B" },
  badges: { flexDirection: "row", flexWrap: "wrap", gap: 6 },
  badge: {
    fontSize: 12,
    backgroundColor: "#EFF6FF",
    color: "#1D4ED8",
    paddingHorizontal: 8,
    paddingVertical: 4,
    borderRadius: 6,
  },
  staleBadge: {
    fontSize: 12,
    backgroundColor: "#FEF3C7",
    color: "#92400E",
    paddingHorizontal: 8,
    paddingVertical: 4,
    borderRadius: 6,
  },
  voucher: { marginTop: 8, fontSize: 12, color: "#15803D", fontWeight: "600" },
});
