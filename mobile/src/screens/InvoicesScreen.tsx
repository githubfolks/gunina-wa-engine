import React, { useCallback, useEffect, useState } from "react";
import {
  ActivityIndicator,
  FlatList,
  Linking,
  Pressable,
  RefreshControl,
  StyleSheet,
  Text,
  View,
} from "react-native";

import { apiClient } from "../api/client";
import { useAuth } from "../context/AuthContext";
import type { InvoiceItem } from "../types/api";

export const InvoicesScreen: React.FC = () => {
  const { withAuth, primaryColor } = useAuth();
  const [invoices, setInvoices] = useState<InvoiceItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadInvoices = useCallback(async () => {
    setError(null);
    try {
      const data = await withAuth((token) => apiClient.listInvoices(token));
      setInvoices(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load invoices");
    } finally {
      setLoading(false);
    }
  }, [withAuth]);

  useEffect(() => {
    void loadInvoices();
  }, [loadInvoices]);

  const openInvoice = useCallback(
    async (invoiceId: string) => {
      setError(null);
      try {
        // The browser cannot send our Authorization header, so open a short-lived signed link.
        const url = await withAuth((token) => apiClient.createInvoiceDownloadUrl(token, invoiceId));
        await Linking.openURL(url);
      } catch (err) {
        setError(err instanceof Error ? err.message : "Could not open invoice");
      }
    },
    [withAuth]
  );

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
        data={invoices}
        keyExtractor={(item) => item.id}
        refreshControl={<RefreshControl refreshing={loading} onRefresh={loadInvoices} />}
        ListEmptyComponent={<Text style={styles.empty}>No synced invoices available.</Text>}
        renderItem={({ item }) => (
          <View style={styles.card}>
            <Text style={styles.title}>{item.tally_voucher_no}</Text>
            <Text style={styles.meta}>
              Date: {item.invoice_date} | Amount: Rs.{item.amount}
            </Text>
            {item.has_pdf ? (
              <Pressable
                style={[styles.btn, { backgroundColor: primaryColor }]}
                onPress={() => void openInvoice(item.id)}
              >
                <Text style={styles.btnText}>Download PDF</Text>
              </Pressable>
            ) : (
              <Text style={styles.noPdf}>PDF copy not available yet</Text>
            )}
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
  title: { fontSize: 15, fontWeight: "700", color: "#0F172A", marginBottom: 4 },
  meta: { fontSize: 13, color: "#475569", marginBottom: 12 },
  btn: { borderRadius: 8, paddingVertical: 10, alignItems: "center" },
  btnText: { color: "#FFFFFF", fontWeight: "600", fontSize: 14 },
  noPdf: { fontSize: 13, color: "#94A3B8", fontStyle: "italic" },
});
