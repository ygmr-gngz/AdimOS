'use client'

import { useCallback, useEffect, useState } from 'react'
import { CheckCircle, Lightbulb, RefreshCw, XCircle } from 'lucide-react'
import toast from 'react-hot-toast'
import videoService, { type TopicSuggestion } from '@/services/video.service'

const TYPE_LABELS: Record<string, string> = {
  reels_short: 'Kısa İçerik', soru_cozum: 'Soru Çözümü', motivasyon: 'Motivasyon',
}

function errorMessage(err: unknown, fallback: string): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  if (typeof detail === 'string') return detail
  if (detail && typeof detail === 'object' && 'message' in detail) return String((detail as { message: unknown }).message)
  return fallback
}

/** Sistem konu önerir; kullanıcı onaylayınca video üretimi başlar. */
export default function TopicSuggestions({ onApproved }: { onApproved: () => void }) {
  const [items, setItems] = useState<TopicSuggestion[]>([])
  const [busy, setBusy] = useState<string | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      setItems(await videoService.listSuggestions())
      setLoadError(null)
    } catch (err) {
      setLoadError(errorMessage(err, 'Konu önerileri yüklenemedi'))
    }
  }, [])

  useEffect(() => { load() }, [load])

  const generate = async () => {
    setBusy('generate')
    try {
      const created = await videoService.generateSuggestions()
      toast.success(created ? `${created} yeni konu önerildi` : 'Yeni öneri yok — bekleyenleri onaylayın ya da reddedin')
      await load()
    } catch (err) { toast.error(errorMessage(err, 'Öneri üretilemedi')) }
    finally { setBusy(null) }
  }

  const decide = async (item: TopicSuggestion, approve: boolean) => {
    setBusy(item.id)
    try {
      if (approve) {
        await videoService.approveSuggestion(item.id)
        toast.success('Onaylandı — video üretimi başladı')
        onApproved()
      } else {
        await videoService.rejectSuggestion(item.id)
      }
      setItems(current => current.filter(i => i.id !== item.id))
    } catch (err) { toast.error(errorMessage(err, approve ? 'Onaylanamadı' : 'Reddedilemedi')) }
    finally { setBusy(null) }
  }

  return (
    <section style={{ marginBottom: 28, background: '#fffbeb', border: '1.5px solid #fde68a', borderRadius: 14, padding: '16px 20px' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <Lightbulb size={18} color="#b45309" />
          <strong style={{ color: '#92400e', fontSize: 15 }}>Önerilen Konular</strong>
          <span style={{ color: '#b45309', fontSize: 12 }}>Sistem seçer, siz onaylarsınız</span>
        </div>
        <button
          onClick={generate}
          disabled={busy === 'generate'}
          style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, fontWeight: 600, color: '#92400e', background: '#fef3c7', border: '1px solid #fcd34d', borderRadius: 8, padding: '6px 10px', cursor: 'pointer' }}
        >
          <RefreshCw size={13} /> Yeni konu öner
        </button>
      </div>

      {loadError && <p style={{ margin: '10px 0 0', fontSize: 13, color: '#b91c1c' }}>{loadError}</p>}
      {!loadError && !items.length && (
        <p style={{ margin: '10px 0 0', fontSize: 13, color: '#a16207' }}>
          Onay bekleyen öneri yok. Sistem her sabah 08:30&apos;da yeni konular önerir.
        </p>
      )}

      <div style={{ display: 'grid', gap: 8, marginTop: items.length ? 12 : 0 }}>
        {items.map(item => (
          <article key={item.id} style={{ background: '#fff', border: '1px solid #fde68a', borderRadius: 10, padding: '10px 14px', display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
            <div style={{ flex: 1, minWidth: 220 }}>
              <p style={{ margin: 0, fontSize: 14, fontWeight: 700, color: '#0B2A4A' }}>{item.title}</p>
              <p style={{ margin: '2px 0 0', fontSize: 12, color: '#64748b' }}>
                {TYPE_LABELS[item.type] || item.type} · {item.format}{item.reason ? ` · ${item.reason}` : ''}
              </p>
            </div>
            <button
              onClick={() => decide(item, true)} disabled={busy === item.id}
              style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 13, fontWeight: 600, color: '#fff', background: '#10b981', border: 'none', borderRadius: 8, padding: '7px 12px', cursor: 'pointer' }}
            >
              <CheckCircle size={14} /> Onayla ve üret
            </button>
            <button
              onClick={() => decide(item, false)} disabled={busy === item.id}
              style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 13, color: '#64748b', background: '#f1f5f9', border: '1px solid #e2e8f0', borderRadius: 8, padding: '7px 12px', cursor: 'pointer' }}
            >
              <XCircle size={14} /> Reddet
            </button>
          </article>
        ))}
      </div>
    </section>
  )
}
