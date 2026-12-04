import React, { useState, useEffect, useRef, useCallback, useMemo } from 'react';
import { View, StyleSheet, Alert, Platform } from 'react-native';
import { Text, Button, Card, Chip, ActivityIndicator, Snackbar } from 'react-native-paper';
import { WebView } from 'react-native-webview';
import * as Location from 'expo-location';
import { useNavigation } from '@react-navigation/native';
import NetInfo from '@react-native-community/netinfo';
import { isOnlineState, resolveOnline, onlineForAction } from '../../utils/network';
import { API_BASE_URL } from '../../config';
import { useAuthStore } from '../../store/useAuthStore';
import {
  apiTrackOrder,
  apiMarkPickedUp,
  apiMarkDelivered,
} from '../../api/delivery';
import { useT } from '../../i18n';
import { shouldReconnect, reconnectDelay } from '../../utils/wsReconnect';

// GPS is shared only while the rider is on the way: before pick-up and before delivery
const TRACKED_STATUSES = ['assigned', 'picked_up'];

// Build the Leaflet HTML — shows rider position + destination pin
function buildMapHtml({ riderLat, riderLng, destLat, destLng, destAddress }) {
  const hasRider = riderLat != null && riderLng != null;
  const hasDest  = destLat  != null && destLng  != null;

  const centerLat = hasRider ? riderLat : (hasDest ? destLat : -1.286389);
  const centerLng = hasRider ? riderLng : (hasDest ? destLng : 36.817223);

  return `<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  html,body,#map { margin:0; padding:0; width:100%; height:100%; }
  #addr { position:absolute;bottom:10px;left:50%;transform:translateX(-50%);
          background:rgba(255,255,255,.93);padding:6px 14px;border-radius:20px;
          font-family:sans-serif;font-size:12px;color:#C62828;font-weight:600;
          box-shadow:0 2px 8px rgba(0,0,0,.2);z-index:1000;
          max-width:90%;text-align:center;white-space:nowrap;overflow:hidden;text-overflow:ellipsis; }
</style>
</head>
<body>
${hasDest ? `<div id="addr">📍 ${(destAddress || 'Delivery address').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;')}</div>` : ''}
<div id="map"></div>
<script>
var map = L.map('map').setView([${centerLat}, ${centerLng}], 14);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
  attribution: '© OpenStreetMap', maxZoom: 19,
}).addTo(map);

var riderIcon = L.divIcon({
  html: '<div style="background:#1565C0;color:#fff;border-radius:50%;width:40px;height:40px;display:flex;align-items:center;justify-content:center;font-size:20px;border:3px solid #fff;box-shadow:0 3px 10px rgba(0,0,0,.35)">🏍</div>',
  className:'', iconAnchor:[20,20]
});
var destIcon = L.divIcon({
  html: '<div style="background:#C62828;color:#fff;border-radius:50% 50% 50% 0;width:40px;height:40px;display:flex;align-items:center;justify-content:center;font-size:20px;border:3px solid #fff;box-shadow:0 3px 10px rgba(0,0,0,.35);transform:rotate(-45deg)"><span style="transform:rotate(45deg)">🏠</span></div>',
  className:'', iconAnchor:[20,40]
});

var riderMarker = null;
var destMarker  = null;

${hasRider ? `
riderMarker = L.marker([${riderLat}, ${riderLng}], {icon: riderIcon})
  .addTo(map).bindPopup('📍 You are here');
` : ''}

${hasDest ? `
destMarker = L.marker([${destLat}, ${destLng}], {icon: destIcon})
  .addTo(map).bindPopup(${JSON.stringify('🏠 ' + (destAddress || 'Delivery address'))});
destMarker.openPopup();
` : ''}

${hasRider && hasDest ? `
var bounds = L.latLngBounds([[${riderLat},${riderLng}],[${destLat},${destLng}]]);
map.fitBounds(bounds, { padding: [50, 50] });
` : ''}

function updateRider(lat, lng) {
  if (!riderMarker) {
    riderMarker = L.marker([lat, lng], {icon: riderIcon}).addTo(map).bindPopup('📍 You are here');
  } else {
    riderMarker.setLatLng([lat, lng]);
  }
  // Keep both markers visible
  if (destMarker) {
    var bounds = L.latLngBounds([riderMarker.getLatLng(), destMarker.getLatLng()]);
    map.fitBounds(bounds, { padding: [50, 50], maxZoom: 16 });
  } else {
    map.panTo([lat, lng]);
  }
}

document.addEventListener('message', function(e) {
  try { var m = JSON.parse(e.data); if (m.type === 'rider_location') updateRider(m.lat, m.lng); } catch(err) {}
});
window.addEventListener('message', function(e) {
  try { var m = JSON.parse(e.data); if (m.type === 'rider_location') updateRider(m.lat, m.lng); } catch(err) {}
});
</script>
</body>
</html>`;
}

export default function RiderActiveDeliveryScreen({ route }) {
  const { assignmentOrderId } = route.params;
  const navigation = useNavigation();
  const t          = useT();
  const { token }  = useAuthStore();

  const [assignment, setAssignment] = useState(null);
  const [loading, setLoading]       = useState(true);
  const [loadError, setLoadError]   = useState(false);
  const [actioning, setActioning]   = useState(false);
  const [snack, setSnack]           = useState('');
  const [riderPos, setRiderPos]     = useState(null);
  const [destCoords, setDestCoords] = useState(null);
  // initMapData is set ONCE on first successful load so mapHtml stays stable —
  // subsequent loadAssignment() calls (after pick-up action etc.) update assignment
  // state for the UI cards but do NOT change the WebView source.
  const [initMapData, setInitMapData] = useState(null);
  const mapInitializedRef = useRef(false);

  const webViewRef  = useRef(null);
  const wsRef       = useRef(null);
  const locSubRef   = useRef(null);
  const mountedRef  = useRef(true);
  const navTimerRef = useRef(null);
  useEffect(() => () => {
    mountedRef.current = false;
    clearTimeout(navTimerRef.current);
  }, []);
  // Set once "Delivered" succeeded: tracking stops right away, before the reload
  const [finished, setFinished] = useState(false);

  // ── Load assignment data ─────────────────────────────────────────────────
  const loadAssignment = useCallback(async () => {
    try {
      const data = await apiTrackOrder(assignmentOrderId);
      if (!mountedRef.current) return;
      setAssignment(data);
      setLoadError(false);
      const lat = data?.assignment?.delivery_lat;
      const lng = data?.assignment?.delivery_lng;
      if (lat != null && lng != null) setDestCoords({ lat, lng });
      // Capture initial map data only once — prevents WebView reload on re-fetch
      if (!mapInitializedRef.current) {
        mapInitializedRef.current = true;
        setInitMapData({
          riderLat:    data?.rider_lat ?? null,
          riderLng:    data?.rider_lng ?? null,
          destLat:     lat ?? null,
          destLng:     lng ?? null,
          destAddress: data?.assignment?.delivery_address ?? '',
        });
      }
    } catch {
      if (!mountedRef.current) return;
      setLoadError(true);
      setSnack('Could not load delivery details');
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  }, [assignmentOrderId]);

  useEffect(() => { loadAssignment(); }, [loadAssignment]);

  // mapHtml is built once from initMapData and never changes — live GPS updates
  // go through injectJavaScript so the WebView source prop stays stable.
  const mapHtml = useMemo(() => buildMapHtml({
    riderLat:    initMapData?.riderLat    ?? null,
    riderLng:    initMapData?.riderLng    ?? null,
    destLat:     initMapData?.destLat     ?? null,
    destLng:     initMapData?.destLng     ?? null,
    destAddress: initMapData?.destAddress ?? '',
  }), [initMapData]);

  // ── Location tracking ────────────────────────────────────────────────────
  // Only while the assignment is assigned / picked up: stops after delivery (or cancel).
  const assignmentStatus = assignment?.assignment?.status;
  const tracking = !finished && TRACKED_STATUSES.includes(assignmentStatus);

  useEffect(() => {
    if (!tracking) return undefined;
    let active = true;
    let reconnectTimeout = null;
    let attempts = 0;
    let refusedInARow = 0;

    async function startTracking() {
      const { status } = await Location.requestForegroundPermissionsAsync();
      if (!active) return; // guard: unmount during permission dialog
      if (status !== 'granted') {
        setSnack('Location permission denied — tracking disabled');
        return;
      }
      const servicesOn = await Location.hasServicesEnabledAsync().catch(() => true);
      if (!active) return;
      if (!servicesOn) {
        setSnack('Location is turned off. Turn on location to share your position with the customer.');
        return;
      }

      // Connect WebSocket for live location push
      const wsUrl = API_BASE_URL
        .replace(/^https/, 'wss')
        .replace(/^http/, 'ws')
        .replace(/\/api\/v1\/?$/, '');

      function connectWS() {
        if (!active) return;
        const ws = new WebSocket(`${wsUrl}/ws/delivery/${assignmentOrderId}/?token=${encodeURIComponent(token)}`);
        wsRef.current = ws;

        let opened = false;
        ws.onopen = () => { opened = true; attempts = 0; refusedInARow = 0; };
        ws.onerror = () => {
          if (!active) return;
          setSnack('Live tracking connection issue — reconnecting...');
        };
        ws.onclose = (e) => {
          if (!active) return;
          if (!shouldReconnect(e?.code)) {
            // Refused by the server (not allowed / not found): reconnecting cannot help
            if (e?.code !== 1000) setSnack('Live tracking is not available for this delivery');
            return;
          }
          // The server refuses before accepting, which React Native reports as 1006, not as
          // its 4001/4003 code. Several closes in a row without ever opening while the phone
          // IS online therefore mean "refused": stop instead of retrying forever. Offline,
          // keep retrying (with backoff) so tracking resumes when the network returns.
          const retry = () => {
            if (!active) return;
            setSnack('Live tracking reconnecting...');
            clearTimeout(reconnectTimeout);
            reconnectTimeout = setTimeout(connectWS, reconnectDelay(attempts));
            attempts += 1;
          };
          if (!opened) {
            refusedInARow += 1;
            if (refusedInARow >= 5) {
              NetInfo.fetch().then((net) => {
                if (!active) return;
                if (isOnlineState(net)) {
                  setSnack('Live tracking is not available for this delivery');
                } else {
                  retry();
                }
              }).catch(retry);
              return;
            }
          }
          retry();
        };
        ws.onmessage = (e) => {
          if (!active) return;
          try {
            const m = JSON.parse(e.data);
            if (m.type === 'delivery_status' && m.status === 'cancelled') {
              setSnack('This order has been cancelled by the restaurant');
              loadAssignment();
            }
          } catch { /* ignore */ }
        };
      }

      connectWS();

      // Subscribe to GPS updates — use wsRef.current so reconnected sockets are used
      const sub = await Location.watchPositionAsync(
        { accuracy: Location.Accuracy.High, distanceInterval: 10, timeInterval: 5000 },
        (loc) => {
          if (!active) return;
          const { latitude: lat, longitude: lng } = loc.coords;
          setRiderPos({ lat, lng });

          // Guard against sensor glitches — gate both map injection and WS send on isFinite
          if (typeof lat === 'number' && typeof lng === 'number' && isFinite(lat) && isFinite(lng)) {
            webViewRef.current?.injectJavaScript(`updateRider(${lat}, ${lng}); true;`);
            if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
              wsRef.current.send(JSON.stringify({ type: 'location_update', lat, lng }));
            }
          }
        }
      );
      if (!active) { sub.remove(); return; } // guard: unmount during watchPositionAsync
      locSubRef.current = sub;
    }

    startTracking().catch(() => {
      // watchPositionAsync throws when location services are off or unavailable
      if (active) setSnack('Location is turned off. Turn on location to share your position with the customer.');
    });

    return () => {
      active = false;
      clearTimeout(reconnectTimeout);
      locSubRef.current?.remove();
      locSubRef.current = null;
      if (wsRef.current) { wsRef.current.close(1000); wsRef.current = null; }
    };
  }, [assignmentOrderId, token, tracking]);

  // ── Actions ──────────────────────────────────────────────────────────────
  const handlePickedUp = async () => {
    const net = await NetInfo.fetch();
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack('No internet — connect to mark as picked up'); return; }
    setActioning(true);
    try {
      await apiMarkPickedUp(assignmentOrderId);
      if (!mountedRef.current) return;
      setSnack('Marked as picked up!');
      await loadAssignment();
    } catch (e) {
      if (mountedRef.current) setSnack(e.response?.data?.error || e.response?.data?.detail || 'Could not update status');
    } finally {
      if (mountedRef.current) setActioning(false);
    }
  };

  const handleDelivered = async () => {
    const net = await NetInfo.fetch();
    const netOk = await onlineForAction(net);
    if (netOk === null) return; // another tap is still checking the connection
    if (!netOk) { setSnack('No internet — connect to mark as delivered'); return; }
    Alert.alert(
      t('Confirm Delivery'),
      t('Mark this order as delivered?'),
      [
        { text: t('Cancel'), style: 'cancel' },
        {
          text: t('Delivered'),
          style: 'default',
          onPress: async () => {
            setActioning(true);
            try {
              await apiMarkDelivered(assignmentOrderId);
              if (!mountedRef.current) return;
              setFinished(true); // stops GPS and the live socket now
              setSnack('Delivery complete!');
              clearTimeout(navTimerRef.current);
              navTimerRef.current = setTimeout(() => { if (mountedRef.current) navigation.goBack(); }, 1500);
              // Don't clear actioning on success — component navigates away in 1.5s
              // and clearing it briefly re-enables the button before unmount.
              return;
            } catch (e) {
              if (!mountedRef.current) return;
              setSnack(e.response?.data?.error || e.response?.data?.detail || 'Could not complete delivery');
            }
            setActioning(false);
          },
        },
      ]
    );
  };

  if (loading) {
    return <View style={styles.center}><ActivityIndicator size="large" /></View>;
  }

  if (!assignment || loadError) {
    return (
      <View style={styles.center}>
        <Text style={{ fontFamily: 'Poppins_400Regular', color: '#757575', marginBottom: 16 }}>
          {t('Could not load delivery details')}
        </Text>
        <Button mode="outlined" icon="refresh" onPress={loadAssignment}>
          {t('Retry')}
        </Button>
      </View>
    );
  }

  const a = assignment.assignment;

  const statusColor = { assigned: '#1565C0', picked_up: '#6A1B9A', delivered: '#2E7D32' };
  const col = statusColor[a?.status] || '#757575';

  return (
    <View style={styles.screen}>
      {/* Info strip */}
      <Card style={styles.infoCard}>
        <Card.Content>
          <View style={styles.row}>
            <Text variant="titleMedium" style={styles.bold}>{t('Order #{number}', { number: a?.order_number })}</Text>
            <Chip compact style={{ backgroundColor: col + '22' }} textStyle={{ color: col, fontFamily: 'Poppins_600SemiBold', fontSize: 11 }}>
              {a?.status_display}
            </Chip>
          </View>
          <Text variant="bodySmall" style={styles.addrText}>📍 {a?.delivery_address || t('No address')}</Text>
          <Text variant="bodySmall" style={styles.meta}>{t('Customer:')} {a?.customer_name}</Text>
          <Text variant="bodySmall" style={styles.meta}>{t('Phone:')} {a?.delivery_phone || t('N/A')}</Text>
        </Card.Content>
      </Card>

      {/* Map */}
      <WebView
        ref={webViewRef}
        source={{ html: mapHtml }}
        style={styles.map}
        javaScriptEnabled
        originWhitelist={['*']}
      />

      {/* Action buttons */}
      <View style={styles.actions}>
        {a?.status === 'assigned' && (
          <Button
            mode="contained"
            style={[styles.actionBtn, { backgroundColor: '#6A1B9A' }]}
            labelStyle={{ fontFamily: 'Poppins_700Bold' }}
            loading={actioning}
            disabled={actioning}
            icon="package-up"
            onPress={handlePickedUp}
          >
            {t('Picked Up from Restaurant')}
          </Button>
        )}
        {a?.status === 'picked_up' && (
          <Button
            mode="contained"
            style={[styles.actionBtn, { backgroundColor: '#2E7D32' }]}
            labelStyle={{ fontFamily: 'Poppins_700Bold' }}
            loading={actioning}
            disabled={actioning}
            icon="check-circle"
            onPress={handleDelivered}
          >
            {t('Mark as Delivered')}
          </Button>
        )}
        {a?.status === 'delivered' && (
          <Button
            mode="outlined"
            style={styles.actionBtn}
            labelStyle={{ fontFamily: 'Poppins_600SemiBold' }}
            icon="arrow-left"
            onPress={() => navigation.goBack()}
          >
            {t('Back to Dashboard')}
          </Button>
        )}
      </View>

      <Snackbar visible={!!snack} onDismiss={() => setSnack('')} duration={3000}>{t(snack)}</Snackbar>
    </View>
  );
}

const styles = StyleSheet.create({
  screen:    { flex: 1, backgroundColor: '#F5F5F5' },
  center:    { flex: 1, justifyContent: 'center', alignItems: 'center' },
  infoCard:  { margin: 10, borderRadius: 12 },
  row:       { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', marginBottom: 4 },
  bold:      { fontFamily: 'Poppins_700Bold' },
  addrText:  { fontFamily: 'Poppins_400Regular', color: '#424242', marginVertical: 2 },
  meta:      { fontFamily: 'Poppins_400Regular', color: '#757575', fontSize: 12 },
  map:       { flex: 1, marginHorizontal: 0 },
  actions:   { padding: 12, backgroundColor: '#fff', borderTopWidth: 1, borderTopColor: '#E0E0E0' },
  actionBtn: { borderRadius: 10 },
});
