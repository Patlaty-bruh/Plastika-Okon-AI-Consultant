import { useMemo, useRef, useState } from 'react';
import type { ActivityPoint } from '../../types/api';
import { formatNumber } from '../../utils/format';

interface ActivityChartProps {
  points: ActivityPoint[];
}

const WIDTH = 760;
const HEIGHT = 250;
const PAD_LEFT = 44;
const PAD_RIGHT = 16;
const PAD_TOP = 16;
const PAD_BOTTOM = 34;
const Y_TICKS = 4;

/** «Красивый» верхний предел оси Y: 1/2/5 × 10^n. */
function niceMax(value: number): number {
  if (value <= 0) return 4;
  const exponent = Math.floor(Math.log10(value));
  const base = 10 ** exponent;
  const fraction = value / base;
  let nice: number;
  if (fraction <= 1) nice = 1;
  else if (fraction <= 2) nice = 2;
  else if (fraction <= 5) nice = 5;
  else nice = 10;
  return nice * base;
}

/** Плавная кривая через все точки (Catmull-Rom → Bezier). */
function smoothPath(coords: Array<{ x: number; y: number }>): string {
  if (coords.length === 0) return '';
  if (coords.length === 1) return `M ${coords[0].x} ${coords[0].y}`;
  const path: string[] = [`M ${coords[0].x} ${coords[0].y}`];
  for (let i = 0; i < coords.length - 1; i += 1) {
    const p0 = coords[i - 1] ?? coords[i];
    const p1 = coords[i];
    const p2 = coords[i + 1];
    const p3 = coords[i + 2] ?? p2;
    const c1x = p1.x + (p2.x - p0.x) / 6;
    const c1y = p1.y + (p2.y - p0.y) / 6;
    const c2x = p2.x - (p3.x - p1.x) / 6;
    const c2y = p2.y - (p3.y - p1.y) / 6;
    path.push(`C ${c1x} ${c1y}, ${c2x} ${c2y}, ${p2.x} ${p2.y}`);
  }
  return path.join(' ');
}

/** Линейный график активности запросов (SVG, без внешних библиотек). */
export function ActivityChart({ points }: ActivityChartProps) {
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);

  const model = useMemo(() => {
    const innerWidth = WIDTH - PAD_LEFT - PAD_RIGHT;
    const innerHeight = HEIGHT - PAD_TOP - PAD_BOTTOM;
    const maxValue = niceMax(Math.max(...points.map((point) => point.value), 0));
    const stepX = points.length > 1 ? innerWidth / (points.length - 1) : 0;
    const coords = points.map((point, index) => ({
      x: PAD_LEFT + stepX * index,
      y: PAD_TOP + innerHeight - (point.value / maxValue) * innerHeight,
    }));
    const ticks = Array.from({ length: Y_TICKS + 1 }, (_, index) => {
      const value = (maxValue / Y_TICKS) * index;
      return {
        value,
        y: PAD_TOP + innerHeight - (value / maxValue) * innerHeight,
        label: formatNumber(value),
      };
    });
    const labelEvery = Math.max(1, Math.ceil(points.length / 6));
    return { coords, ticks, maxValue, innerWidth, innerHeight, labelEvery };
  }, [points]);

  if (points.length === 0) {
    return <div className="chart-empty">Нет данных за выбранный период</div>;
  }

  const linePath = smoothPath(model.coords);
  const areaPath =
    model.coords.length > 1
      ? `${linePath} L ${model.coords[model.coords.length - 1].x} ${
          PAD_TOP + model.innerHeight
        } L ${model.coords[0].x} ${PAD_TOP + model.innerHeight} Z`
      : '';
  const hovered = hoverIndex !== null ? points[hoverIndex] : null;
  const hoveredCoord = hoverIndex !== null ? model.coords[hoverIndex] : null;

  const handleMove = (clientX: number) => {
    const rect = wrapRef.current?.getBoundingClientRect();
    if (!rect || rect.width === 0) return;
    const svgX = ((clientX - rect.left) / rect.width) * WIDTH;
    const ratio = Math.min(1, Math.max(0, (svgX - PAD_LEFT) / model.innerWidth));
    setHoverIndex(Math.round(ratio * (points.length - 1)));
  };

  return (
    <div
      ref={wrapRef}
      className="chart-wrap"
      style={{ position: 'relative' }}
      onMouseMove={(event) => handleMove(event.clientX)}
      onMouseLeave={() => setHoverIndex(null)}
    >
      <svg viewBox={`0 0 ${WIDTH} ${HEIGHT}`} style={{ width: '100%', height: 'auto', display: 'block' }}>
        <defs>
          <linearGradient id="activity-fill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#8b6ef7" stopOpacity="0.22" />
            <stop offset="100%" stopColor="#8b6ef7" stopOpacity="0" />
          </linearGradient>
        </defs>

        {model.ticks.map((tick) => (
          <g key={tick.value}>
            <line
              x1={PAD_LEFT}
              x2={WIDTH - PAD_RIGHT}
              y1={tick.y}
              y2={tick.y}
              stroke="#1e1f2a"
              strokeWidth="1"
            />
            <text
              x={PAD_LEFT - 10}
              y={tick.y + 4}
              textAnchor="end"
              fontSize="11"
              fill="#62677a"
            >
              {tick.label}
            </text>
          </g>
        ))}

        {points.map((point, index) => {
          if (index % model.labelEvery !== 0 && index !== points.length - 1) return null;
          const coord = model.coords[index];
          return (
            <text
              key={`${point.label}-${index}`}
              x={coord.x}
              y={HEIGHT - 10}
              textAnchor="middle"
              fontSize="11"
              fill="#62677a"
            >
              {point.label}
            </text>
          );
        })}

        {areaPath ? <path d={areaPath} fill="url(#activity-fill)" /> : null}
        <path
          d={linePath}
          fill="none"
          stroke="#e8e9f0"
          strokeWidth="2.2"
          strokeLinejoin="round"
          strokeLinecap="round"
        />

        {hoveredCoord ? (
          <>
            <line
              x1={hoveredCoord.x}
              x2={hoveredCoord.x}
              y1={PAD_TOP}
              y2={PAD_TOP + model.innerHeight}
              stroke="#8b6ef7"
              strokeWidth="1"
              strokeDasharray="3 4"
            />
            <circle cx={hoveredCoord.x} cy={hoveredCoord.y} r="5" fill="#8b6ef7" stroke="#13141c" strokeWidth="2" />
          </>
        ) : null}
      </svg>

      {hovered && hoveredCoord ? (
        <div
          style={{
            position: 'absolute',
            left: `${(hoveredCoord.x / WIDTH) * 100}%`,
            top: 0,
            transform: 'translate(-50%, -4px)',
            background: '#181922',
            border: '1px solid #2c2e3c',
            borderRadius: 8,
            padding: '5px 9px',
            fontSize: 12,
            whiteSpace: 'nowrap',
            pointerEvents: 'none',
          }}
        >
          <span style={{ color: '#8b90a4' }}>{hovered.label}: </span>
          <strong>{formatNumber(hovered.value)}</strong>
        </div>
      ) : null}
    </div>
  );
}
