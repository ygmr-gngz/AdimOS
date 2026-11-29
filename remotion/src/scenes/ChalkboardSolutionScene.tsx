/**
 * ChalkboardSolutionScene — Öğretmen tahtasında soru çözermiş gibi pedagojik sahne.
 *
 * Sol panel (38%): Soru kartı, verilenler, istenen, yöntem
 * Sağ panel (62%): Tahta — adımlar sırayla canlanır; aktif satır tam opaklık, geçenler soluk
 * Alt bar: common_mistake (kırmızı) veya exam_tip (amber) veya ikisi sırayla
 * Final: answer (yeşil kutu) sahnenin son %10'unda görünür
 *
 * Font fallback zinciri matematik sembolleri için Noto Sans kullanır.
 */
import type { CSSProperties } from 'react'
import { interpolate, useCurrentFrame, useVideoConfig, Audio, staticFile } from 'remotion'
import { Scene, BrandConfig, ChalkboardStep } from '../types'
import { LESSON_PALETTE as L } from '../brand'

interface Props { scene: Scene; brand: BrandConfig }

// ── Renk haritası ─────────────────────────────────────────────
const STEP_COLORS: Record<string, string> = {
  navy:  L.NAVY,
  blue:  L.BLUE,
  red:   L.RED,
  green: L.GREEN,
  amber: L.AMBER,
  gold:  L.GOLD,
}

function stepColor(step: ChalkboardStep): string {
  if (step.step_type === 'common_mistake') return L.RED
  if (step.step_type === 'verification')   return L.GREEN
  if (step.step_type === 'answer')         return L.GREEN
  if (step.step_type === 'exam_tip')       return L.AMBER
  if (step.color)                          return STEP_COLORS[step.color] ?? L.NAVY
  return L.NAVY
}

// ── Matematik-uyumlu font zinciri ────────────────────────────
const MATH_FONT = '"Noto Sans", "Lato", "DejaVu Sans", Arial, sans-serif'
const HEAD_FONT = '"Playfair Display", "Noto Sans", serif'

// ── Sol panel: soru kartı ────────────────────────────────────
function QuestionPanel({ scene, brand, fadeIn }: {
  scene: Scene; brand: BrandConfig; fadeIn: number
}) {
  const options = scene.options ?? []
  const questionLength = scene.question_text?.length ?? 0
  const contextLength = scene.context_text?.length ?? 0
  const optionMax = Math.max(0, ...options.map(option => option.text.length))
  const questionFont = questionLength > 165 ? 24 : questionLength > 105 ? 28 : 32
  const contextFont = contextLength > 220 ? 17 : contextLength > 130 ? 20 : 23
  const optionFont = optionMax > 70 ? 18 : optionMax > 45 ? 20 : 22
  return (
    <div style={{
      width: '56%', height: '100%',
      background: '#FDFDFB',
      display: 'flex', flexDirection: 'column',
      padding: '74px 64px 42px',
      position: 'relative', zIndex: 2,
      opacity: fadeIn,
    }}>
      {/* Soru etiketi */}
      <div style={{
        display: 'inline-flex', alignItems: 'center', gap: 8,
        background: 'transparent', borderRadius: 0,
        padding: 0, marginBottom: 22, alignSelf: 'flex-start',
      }}>
        {scene.question_number && (
          <span style={{ fontSize: 12, fontWeight: 900, color: L.GOLD, fontFamily: 'Lato', letterSpacing: 1 }}>
            {scene.question_number}
          </span>
        )}
        <span style={{ fontSize: 12, fontWeight: 800, color: L.NAVY, fontFamily: 'Lato', letterSpacing: 1.5 }}>
          SORU METNİ
        </span>
      </div>

      {/* Referans metin — context_text */}
      {scene.context_text && scene.context_text.trim() && (
        <div style={{
          background: 'rgba(11,42,74,0.04)',
          border: `1.5px solid ${L.NAVY}30`,
          borderLeft: `3px solid ${L.NAVY}`,
          borderRadius: 8, padding: '9px 12px', marginBottom: 12,
        }}>
          <div style={{
            fontSize: 9, fontWeight: 800, color: L.NAVY, letterSpacing: 2,
            textTransform: 'uppercase' as const, fontFamily: 'Lato', marginBottom: 4,
          }}>
            REFERANS METİN
          </div>
          <p style={{
            fontSize: contextFont, color: L.DARK, lineHeight: 1.45, margin: 0,
            fontFamily: HEAD_FONT, fontStyle: 'italic',
          }}>
            {scene.context_text}
          </p>
        </div>
      )}

      {/* Soru metni */}
      {scene.question_text && (
        <div style={{
          background: L.NAVY_DIM, border: `1.5px solid ${L.BORDER}`,
          borderRadius: 12, padding: '12px 14px', marginBottom: 14,
        }}>
          <p style={{
            fontSize: questionFont, fontFamily: HEAD_FONT, fontWeight: 650,
            color: L.DARK, lineHeight: 1.38, margin: 0,
          }}>
            {scene.question_text}
          </p>
        </div>
      )}

      {/* Seçenekler (A-E) */}
      {options.length > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 5, marginBottom: 12 }}>
          {options.map(opt => (
            <div key={opt.label} style={{
              display: 'flex', alignItems: 'flex-start', gap: 8,
            }}>
              <div style={{
                width: 24, height: 24, borderRadius: '50%', flexShrink: 0,
                background: L.NAVY, color: '#fff',
                fontWeight: 800, fontSize: 12,
                display: 'flex', alignItems: 'center', justifyContent: 'center',
                marginTop: 2,
              }}>
                {opt.label}
              </div>
              <span style={{ fontSize: optionFont, color: L.MID, lineHeight: 1.35 }}>{opt.text}</span>
            </div>
          ))}
        </div>
      )}

      {/* Verilenler */}
      {scene.given && scene.given.length > 0 && (
        <div style={{ marginBottom: 18 }}>
          <div style={{
            fontSize: 11, fontWeight: 800, color: L.NAVY, letterSpacing: 2,
            textTransform: 'uppercase', marginBottom: 8, fontFamily: 'Lato',
          }}>
            VERİLENLER
          </div>
          <div style={{
            background: 'rgba(43,127,224,0.07)', border: '1px solid rgba(43,127,224,0.20)',
            borderRadius: 10, padding: '12px 16px',
            display: 'flex', flexDirection: 'column', gap: 7,
          }}>
            {scene.given.map((g, i) => (
              <div key={i} style={{ display: 'flex', alignItems: 'baseline', gap: 10 }}>
                <div style={{
                  width: 6, height: 6, borderRadius: 3, background: L.BLUE,
                  flexShrink: 0, marginTop: 2,
                }} />
                <span style={{
                  fontSize: 22, color: L.DARK, fontFamily: MATH_FONT,
                  fontWeight: 700, lineHeight: 1.45,
                }}>
                  {g}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* İstenen */}
      {scene.asked && (
        <div style={{ marginBottom: 18 }}>
          <div style={{
            fontSize: 11, fontWeight: 800, color: L.NAVY, letterSpacing: 2,
            textTransform: 'uppercase', marginBottom: 8, fontFamily: 'Lato',
          }}>
            İSTENEN
          </div>
          <div style={{
            background: L.GOLD_DIM, border: `1px solid ${L.GOLD}`,
            borderRadius: 10, padding: '10px 16px',
          }}>
            <span style={{
              fontSize: 26, color: L.NAVY, fontFamily: MATH_FONT,
              fontWeight: 800,
            }}>
              {scene.asked}
            </span>
          </div>
        </div>
      )}

      {/* Yöntem */}
      {scene.method_text && (
        <div>
          <div style={{
            fontSize: 11, fontWeight: 800, color: L.NAVY, letterSpacing: 2,
            textTransform: 'uppercase', marginBottom: 8, fontFamily: 'Lato',
          }}>
            YÖNTEM
          </div>
          <p style={{
            fontSize: 14, color: L.MID, lineHeight: 1.65, margin: 0,
            fontFamily: 'Lato',
          }}>
            {scene.method_text}
          </p>
        </div>
      )}

      {/* Alt: ders adı */}
      <div style={{ marginTop: 'auto', paddingTop: 16 }}>
        {scene.title && (
          <span style={{ fontSize: 11, color: L.DIM, fontFamily: 'Lato' }}>
            {scene.title}
          </span>
        )}
        <div style={{
          fontSize: 11, fontWeight: 700, color: L.NAVY,
          fontFamily: 'Lato', opacity: 0.6, marginTop: 4,
        }}>
          {brand.handle ?? '@adimmusavir'}
        </div>
      </div>
    </div>
  )
}

// ── Yerleşim sabitleri ───────────────────────────────────────
// Alt bilgi barı (sık hata / ipucu / cevap) için yer baştan ayrılır: bar
// sonradan belirdiğinde tahta küçülüp içerik aşağı kaymaz, cevap da
// composition'ın sosyal footer'ının (40px) altında kalmaz.
const FOOTER_H = 40
const BAR_H = 84
const ROW_MARGIN_TOP = 58
const ROW_MARGIN_X = 60
const ROW_BORDER = 7
const BOARD_BORDER = 9
const BOARD_PAD_TOP = 48
const BOARD_PAD_BOTTOM = 36
const BOARD_PAD_X = 46
const BOARD_HEADING_H = 84   // "ÇÖZÜM" başlığı + alt boşluk
const STEP_GAP = 18

function rowMarginBottom(hasBar: boolean): number {
  return hasBar ? FOOTER_H + BAR_H + 14 : 42
}

function stepFontSize(step: ChalkboardStep, isActive: boolean): number {
  return step.board_text.length > 42 ? (isActive ? 34 : 30) : (isActive ? 46 : 39)
}

/** Bir adımın tahtada kaplayacağı yükseklik (aktif = en büyük hâliyle, temkinli tahmin). */
function estimateStepHeight(step: ChalkboardStep, textWidth: number): number {
  const size = stepFontSize(step, true)
  const charsPerLine = Math.max(8, Math.floor(textWidth / (size * 0.6)))
  const lines = Math.max(1, Math.ceil(step.board_text.length / charsPerLine))
  let h = lines * size * 1.4 + 5
  if (step.step_type && step.step_type !== 'solve') h += 18
  if (step.step_type === 'verification') h += 8
  if (step.annotation) {
    const annLines = Math.max(1, Math.ceil(step.annotation.length / Math.floor(textWidth / 7)))
    h += annLines * 13 * 1.55 + 6
  }
  return h
}

/** Adımları tahtaya sığan sayfalara böler; tahta dolunca yeni sayfadan devam edilir. */
export function paginateSteps(steps: ChalkboardStep[], textWidth: number, maxHeight: number): number[][] {
  const pages: number[][] = []
  let current: number[] = []
  let used = 0
  steps.forEach((step, i) => {
    const h = estimateStepHeight(step, textWidth)
    const next = current.length ? used + STEP_GAP + h : h
    if (current.length && next > maxHeight) {
      pages.push(current)
      current = [i]
      used = h
    } else {
      current.push(i)
      used = next
    }
  })
  if (current.length) pages.push(current)
  return pages
}

// ── Sağ panel: tahta ─────────────────────────────────────────
function ChalkboardPanel({ steps, frame, totalFrames, brand, hasBar }: {
  steps: ChalkboardStep[]
  frame: number
  totalFrames: number
  brand: BrandConfig
  hasBar: boolean
}) {
  const { width: videoWidth, height: videoHeight } = useVideoConfig()
  // "Solve" ve diğer normal adımlar — common_mistake/exam_tip/answer hariç
  const boardSteps = steps.filter(
    s => s.step_type !== 'common_mistake' && s.step_type !== 'exam_tip' && s.step_type !== 'answer',
  )
  const N = boardSteps.length
  if (N === 0) return null

  // Her adım için reveal frame (eşit dağılım, max %85 zaman)
  const usableFrames = Math.floor(totalFrames * 0.85)
  const revealFrame  = (i: number) => Math.floor((i / N) * usableFrames)
  const nextReveal   = (i: number) => i < N - 1 ? revealFrame(i + 1) : usableFrames

  // Tahtanın gerçek iç ölçüleri → adımlar sayfalara bölünür
  const rowInnerH = videoHeight - ROW_MARGIN_TOP - rowMarginBottom(hasBar) - ROW_BORDER * 2
  const boardH = rowInnerH - 80
  const stepsAreaH = boardH - BOARD_BORDER * 2 - BOARD_PAD_TOP - BOARD_PAD_BOTTOM - BOARD_HEADING_H
  const rowInnerW = videoWidth - ROW_MARGIN_X * 2 - ROW_BORDER * 2
  const textWidth = rowInnerW * 0.44 - 34 - BOARD_BORDER * 2 - BOARD_PAD_X * 2 - 17
  const pages = paginateSteps(boardSteps, textWidth, stepsAreaH)

  // Ekrandaki sayfa = en son açılan adımın sayfası
  let activeIndex = 0
  for (let i = 0; i < N; i++) if (frame >= revealFrame(i)) activeIndex = i
  const pageIndex = Math.max(0, pages.findIndex(page => page.includes(activeIndex)))
  const visible = new Set(pages[pageIndex] ?? [])

  return (
    <div style={{
      width: '44%', height: 'calc(100% - 80px)',
      background: '#FDFDFB',
      display: 'flex', flexDirection: 'column',
      padding: `${BOARD_PAD_TOP}px ${BOARD_PAD_X}px ${BOARD_PAD_BOTTOM}px`,
      margin: '40px 34px 40px 0',
      border: '9px solid #111111', borderRadius: 30,
      position: 'relative', zIndex: 2, boxSizing: 'border-box',
    }}>
      {/* Tahta başlığı */}
      <div style={{
        display: 'flex', alignItems: 'center', gap: 12, marginBottom: 28,
      }}>
        <div style={{ width: 5, height: 28, borderRadius: 3, background: L.NAVY }} />
        <span style={{
          fontSize: 44, fontWeight: 900, color: '#111111',
          fontFamily: 'Lato', letterSpacing: 1, textTransform: 'uppercase',
        }}>
          Çözüm
        </span>
        {pages.length > 1 && (
          <span style={{
            marginLeft: 'auto', fontSize: 20, fontWeight: 800, color: L.MID,
            fontFamily: 'Lato', letterSpacing: 1,
          }}>
            {pageIndex + 1} / {pages.length}
          </span>
        )}
      </div>

      {/* Adımlar — yalnız geçerli sayfa; tahta dolunca temiz sayfadan devam eder */}
      <div style={{ display: 'flex', flexDirection: 'column', gap: STEP_GAP, flex: 1, overflow: 'hidden' }}>
        {boardSteps.map((step, i) => {
          if (!visible.has(i)) return null
          const rf = revealFrame(i)
          const nr = nextReveal(i)
          const opacity = interpolate(frame, [rf, rf + 18], [0, 1], { extrapolateRight: 'clamp' })
          const tx      = interpolate(frame, [rf, rf + 18], [-14, 0], { extrapolateRight: 'clamp' })
          const isActive = frame >= rf && frame < nr
          const isPast   = frame >= nr
          const color    = stepColor(step)
          const isSpecial = step.step_type === 'verification'

          // "Tahta yazısı" — aktif satırın altında büyüyen çizgi
          const lineGrow = interpolate(frame, [rf, rf + 22], [0, 1], { extrapolateRight: 'clamp' })

          return (
            <div key={i} style={{
              opacity: opacity * (isPast ? 0.65 : 1),
              transform: `translateX(${tx}px)`,
            }}>
              <div style={{
                display: 'flex', alignItems: 'flex-start', gap: 14,
              }}>
                {/* Sol aksent çizgisi */}
                <div style={{
                  width: 3, flexShrink: 0,
                  alignSelf: 'stretch',
                  background: isActive ? color : (isPast ? L.BORDER : 'transparent'),
                  borderRadius: 2,
                  transition: 'background 0.2s',
                }} />

                <div style={{ flex: 1 }}>
                  {/* Adım etiketi */}
                  {step.step_type && step.step_type !== 'solve' && (
                    <div style={{
                      fontSize: 10, fontWeight: 800, color: color,
                      letterSpacing: 1.5, textTransform: 'uppercase',
                      fontFamily: 'Lato', marginBottom: 4,
                    }}>
                      {step.step_type === 'verification' ? 'KONTROL' :
                       step.step_type === 'given'        ? 'VERİLEN' :
                       step.step_type === 'asked'        ? 'İSTENEN' :
                       step.step_type === 'method'       ? 'YÖNTEM'  : ''}
                    </div>
                  )}

                  {/* Tahta metni */}
                  <div style={{
                    fontSize: stepFontSize(step, isActive),
                    fontFamily: MATH_FONT,
                    fontWeight: isActive ? 700 : 600,
                    color: isActive ? color : (isPast ? L.MID : color),
                    lineHeight: 1.4,
                    letterSpacing: 0.5,
                    background: isSpecial && isActive
                      ? 'rgba(34,197,94,0.08)'
                      : 'transparent',
                    borderRadius: isSpecial ? 6 : 0,
                    padding: isSpecial ? '4px 8px' : 0,
                    display: 'inline-block',
                  }}>
                    {step.board_text}
                  </div>

                  {/* Tahta yazısı alt çizgi animasyonu (sadece aktif adım) */}
                  {isActive && (
                    <div style={{
                      height: 2,
                      width: `${lineGrow * 100}%`,
                      background: `linear-gradient(90deg, ${color}, transparent)`,
                      borderRadius: 1, marginTop: 3, opacity: 0.4,
                    }} />
                  )}

                  {/* Açıklama notu */}
                  {step.annotation && isActive && (
                    <div style={{
                      fontSize: 13, color: L.MID, fontFamily: 'Lato',
                      marginTop: 6, lineHeight: 1.55, fontStyle: 'italic',
                      opacity: interpolate(frame, [rf + 14, rf + 28], [0, 1], { extrapolateRight: 'clamp' }),
                    }}>
                      ↳ {step.annotation}
                    </div>
                  )}
                </div>
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}

// ── Ana bileşen ───────────────────────────────────────────────
export function ChalkboardSolutionScene({ scene, brand }: Props) {
  const frame      = useCurrentFrame()
  const { durationInFrames } = useVideoConfig()
  const totalFrames = durationInFrames
  const steps      = scene.chalkboard_steps ?? []

  const fadeIn     = interpolate(frame, [0, 20], [0, 1], { extrapolateRight: 'clamp' })

  // Alt bar: common_mistake %70'den itibaren, exam_tip %82'den, answer %90'dan
  const mistakeIn  = interpolate(frame, [Math.floor(totalFrames * 0.70), Math.floor(totalFrames * 0.70) + 20], [0, 1], { extrapolateRight: 'clamp' })
  const tipIn      = interpolate(frame, [Math.floor(totalFrames * 0.82), Math.floor(totalFrames * 0.82) + 18], [0, 1], { extrapolateRight: 'clamp' })
  const answerIn   = interpolate(frame, [Math.floor(totalFrames * 0.90), Math.floor(totalFrames * 0.90) + 15], [0, 1], { extrapolateRight: 'clamp' })

  const showMistake = !!scene.common_mistake && frame >= Math.floor(totalFrames * 0.70)
  const showTip     = !!scene.exam_tip       && frame >= Math.floor(totalFrames * 0.82)
  const showAnswer  = !!scene.answer         && frame >= Math.floor(totalFrames * 0.90)
  const hasBar      = !!(scene.common_mistake || scene.exam_tip || scene.answer)
  const clamp2: CSSProperties = {
    display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden',
  }

  return (
    <div style={{
      width: '100%', height: '100%',
      background: '#FFFEFB',
      display: 'flex', flexDirection: 'column',
      fontFamily: MATH_FONT,
      overflow: 'hidden', position: 'relative',
    }}>
      {/* Marka filigranı */}
      {/* BrandOverlay composition seviyesinde eklenir */}

      <div style={{
        position: 'absolute', top: 6, left: 0, right: 0, zIndex: 20,
        textAlign: 'center', fontFamily: 'Lato', fontWeight: 900,
        fontSize: 42, color: '#111111',
      }}>
        {scene.question_number ? `SORU: ${scene.question_number}` : 'SORU ÇÖZÜMÜ'}
      </div>

      {/* Ana satır: sol + sağ panel */}
      <div style={{
        display: 'flex', flex: 1, overflow: 'hidden',
        margin: `${ROW_MARGIN_TOP}px ${ROW_MARGIN_X}px ${rowMarginBottom(hasBar)}px`, background: '#FDFDFB',
        border: `${ROW_BORDER}px solid #0B2A4A`, borderRadius: 28,
      }}>
        <QuestionPanel scene={scene} brand={brand} fadeIn={fadeIn} />
        <ChalkboardPanel steps={steps} frame={frame} totalFrames={totalFrames} brand={brand} hasBar={hasBar} />
      </div>

      {/* Alt bilgi barı — common_mistake / exam_tip / answer */}
      {(showMistake || showTip || showAnswer) && (
        <div style={{
          position: 'absolute', left: ROW_MARGIN_X, right: ROW_MARGIN_X,
          bottom: FOOTER_H + 6, height: BAR_H, boxSizing: 'border-box',
          padding: '0 8px',
          display: 'flex', gap: 20, alignItems: 'center',
          zIndex: 5, overflow: 'hidden',
        }}>
          {showMistake && (
            <div style={{
              display: 'flex', alignItems: 'center', gap: 10, flex: 1,
              opacity: mistakeIn, transform: `translateY(${(1 - mistakeIn) * 8}px)`,
            }}>
              <span style={{ fontSize: 16 }}>⚠️</span>
              <span style={{
                fontSize: 22, color: L.RED, fontFamily: 'Lato',
                fontWeight: 700, lineHeight: 1.3, ...clamp2,
              }}>
                {scene.common_mistake}
              </span>
            </div>
          )}
          {showTip && (
            <div style={{
              display: 'flex', alignItems: 'center', gap: 10, flex: 1,
              opacity: tipIn, transform: `translateY(${(1 - tipIn) * 8}px)`,
            }}>
              <span style={{ fontSize: 16 }}>💡</span>
              <span style={{
                fontSize: 22, color: L.AMBER, fontFamily: 'Lato',
                fontWeight: 700, lineHeight: 1.3, ...clamp2,
              }}>
                {scene.exam_tip}
              </span>
            </div>
          )}
          {showAnswer && (
            <div style={{
              display: 'flex', alignItems: 'center', gap: 12,
              background: L.GREEN_BG, border: `2px solid ${L.GREEN}`,
              borderRadius: 10, padding: '8px 20px', flexShrink: 0, maxWidth: '55%',
              marginLeft: 'auto',
              opacity: answerIn, transform: `scale(${0.92 + 0.08 * answerIn})`,
            }}>
              <span style={{ fontSize: 14 }}>✅</span>
              <span style={{
                fontSize: (scene.answer?.length ?? 0) > 60 ? 27 : 36, color: '#166534', fontFamily: MATH_FONT,
                fontWeight: 900, letterSpacing: 0.5,
              }}>
                {scene.answer}
              </span>
            </div>
          )}
        </div>
      )}

      {scene.tts_url && <Audio src={/^(https?:|data:)/.test(scene.tts_url) ? scene.tts_url : staticFile(scene.tts_url.replace(/^\//, ''))} />}
    </div>
  )
}
