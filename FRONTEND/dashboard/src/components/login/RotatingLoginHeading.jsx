import React, { useEffect, useId, useRef, useState } from 'react';

const RotatingLoginHeading = ({
  mainText,
  ringText,
  className = '',
}) => {
  const normalizedRingText = String(ringText || '').trim();
  const repeatedRingText = normalizedRingText
    ? `• ${normalizedRingText} `.repeat(6)
    : '';
  const OUTER_CENTER = 150;
  const OUTER_RADIUS = 58;
  const RING_TEXT_RADIUS = 68;
  const IMAGE_SCALE = 0.62;
  const MAX_CENTER_OFFSET = 120;
  const PARALLAX_STRENGTH = 0.24;
  const VERTICAL_OFFSET_FACTOR = 0.45;
  const OFFSET_BASE_SMOOTHING = 0.04;
  const OFFSET_MAX_SMOOTHING = 0.18;
  const EXPANSION_SMOOTHING = 0.42;
  const SHRINK_CENTER_HOLD = 0.22;
  const [contactPoint, setContactPoint] = useState({ x: 150, y: 60 });
  const [progress, setProgress] = useState(0);
  const [targetProgress, setTargetProgress] = useState(0);
  const [centerOffset, setCenterOffset] = useState({ x: 0, y: 0 });
  const rafRef = useRef(null);
  const offsetRafRef = useRef(null);
  const isPointerInsideCircleRef = useRef(false);
  const offsetBurstUntilRef = useRef(0);
  const circleContainerRef = useRef(null);
  const targetOffsetRef = useRef({ x: 0, y: 0 });
  const currentOffsetRef = useRef({ x: 0, y: 0 });
  const isWindowPointerActiveRef = useRef(true);
  const expandingCircleClipId = useId();
  const EXIT_BURST_MS = 220;
  const INSIDE_SPEED_FACTOR = 0.48;
  const EXIT_BURST_FACTOR = 2.2;

  const getEventPoint = (event) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const x = ((event.clientX - rect.left) / rect.width) * 300;
    const y = ((event.clientY - rect.top) / rect.height) * 300;
    return {
      x: Math.max(0, Math.min(300, x)),
      y: Math.max(0, Math.min(300, y)),
    };
  };

  const getPointOnOuterCircle = (point) => {
    const dx = point.x - OUTER_CENTER;
    const dy = point.y - OUTER_CENTER;
    const distance = Math.hypot(dx, dy) || 1;
    return {
      x: OUTER_CENTER + (dx / distance) * OUTER_RADIUS,
      y: OUTER_CENTER + (dy / distance) * OUTER_RADIUS,
    };
  };

  useEffect(() => {
    const animate = () => {
      setProgress((prev) => {
        const diff = targetProgress - prev;
        if (Math.abs(diff) < 0.0015) {
          return targetProgress;
        }
        return prev + diff * EXPANSION_SMOOTHING;
      });
      rafRef.current = requestAnimationFrame(animate);
    };
    rafRef.current = requestAnimationFrame(animate);
    return () => {
      if (rafRef.current) {
        cancelAnimationFrame(rafRef.current);
      }
    };
  }, [targetProgress]);

  useEffect(() => {
    const updateOffsetFromPointer = (clientX, clientY) => {
      const rect = circleContainerRef.current?.getBoundingClientRect();
      if (!rect) return;
      const centerX = rect.left + rect.width / 2;
      const centerY = rect.top + rect.height / 2;
      const centerDriftX = Math.max(
        -MAX_CENTER_OFFSET,
        Math.min(MAX_CENTER_OFFSET, (centerX - clientX) * PARALLAX_STRENGTH)
      );
      const centerDriftY = Math.max(
        -MAX_CENTER_OFFSET,
        Math.min(
          MAX_CENTER_OFFSET,
          (centerY - clientY) * PARALLAX_STRENGTH * VERTICAL_OFFSET_FACTOR
        )
      );
      targetOffsetRef.current = { x: centerDriftX, y: centerDriftY };
    };

    const handleWindowMouseMove = (event) => {
      if (!isWindowPointerActiveRef.current) {
        isWindowPointerActiveRef.current = true;
      }
      updateOffsetFromPointer(event.clientX, event.clientY);
    };

    const handleWindowLeave = () => {
      isWindowPointerActiveRef.current = false;
      targetOffsetRef.current = { ...currentOffsetRef.current };
    };

    const animateOffset = () => {
      setCenterOffset((prev) => {
        const dx = targetOffsetRef.current.x - prev.x;
        const dy = targetOffsetRef.current.y - prev.y;
        if (Math.abs(dx) < 0.01 && Math.abs(dy) < 0.01) {
          currentOffsetRef.current = prev;
          return prev;
        }
        const distance = Math.hypot(dx, dy);
        const dynamicSmoothing = Math.max(
          OFFSET_BASE_SMOOTHING,
          Math.min(OFFSET_MAX_SMOOTHING, OFFSET_BASE_SMOOTHING + distance / 420)
        );
        const now = Date.now();
        const isBurstActive = now < offsetBurstUntilRef.current;
        const speedFactor = isBurstActive
          ? EXIT_BURST_FACTOR
          : (isPointerInsideCircleRef.current ? INSIDE_SPEED_FACTOR : 1);
        const adjustedSmoothing = Math.min(0.45, dynamicSmoothing * speedFactor);
        const next = {
          x: prev.x + dx * adjustedSmoothing,
          y: prev.y + dy * adjustedSmoothing,
        };
        currentOffsetRef.current = next;
        return next;
      });
      offsetRafRef.current = requestAnimationFrame(animateOffset);
    };

    window.addEventListener('mousemove', handleWindowMouseMove);
    window.addEventListener('mouseleave', handleWindowLeave);
    offsetRafRef.current = requestAnimationFrame(animateOffset);

    return () => {
      window.removeEventListener('mousemove', handleWindowMouseMove);
      window.removeEventListener('mouseleave', handleWindowLeave);
      if (offsetRafRef.current) {
        cancelAnimationFrame(offsetRafRef.current);
      }
    };
  }, []);

  const handlePointerEnter = (event) => {
    const rawPoint = getEventPoint(event);
    const dx = rawPoint.x - OUTER_CENTER;
    const dy = rawPoint.y - OUTER_CENTER;
    const isInsideCircle = Math.hypot(dx, dy) <= OUTER_RADIUS;
    isPointerInsideCircleRef.current = isInsideCircle;
    if (isInsideCircle) {
      const point = getPointOnOuterCircle(rawPoint);
      setContactPoint(point);
      setTargetProgress(1);
    }
  };

  const handlePointerMove = (event) => {
    const rawPoint = getEventPoint(event);
    const dx = rawPoint.x - OUTER_CENTER;
    const dy = rawPoint.y - OUTER_CENTER;
    const isInsideCircle = Math.hypot(dx, dy) <= OUTER_RADIUS;
    const wasInsideCircle = isPointerInsideCircleRef.current;

    if (!wasInsideCircle && isInsideCircle) {
      const point = getPointOnOuterCircle(rawPoint);
      setContactPoint(point);
      setTargetProgress(1);
    } else if (wasInsideCircle && !isInsideCircle) {
      const point = getPointOnOuterCircle(rawPoint);
      setContactPoint(point);
      setTargetProgress(0);
      offsetBurstUntilRef.current = Date.now() + EXIT_BURST_MS;
    }

    isPointerInsideCircleRef.current = isInsideCircle;
  };

  const handlePointerLeave = () => {
    if (isPointerInsideCircleRef.current) {
      setTargetProgress(0);
      offsetBurstUntilRef.current = Date.now() + EXIT_BURST_MS;
    }
    isPointerInsideCircleRef.current = false;
  };

  const centerProgress = targetProgress === 0
    ? (progress > 1 - SHRINK_CENTER_HOLD
      ? 1
      : Math.max(0, Math.min(1, progress / (1 - SHRINK_CENTER_HOLD))))
    : progress;
  const animatedCenter = {
    x: contactPoint.x + (OUTER_CENTER - contactPoint.x) * centerProgress,
    y: contactPoint.y + (OUTER_CENTER - contactPoint.y) * centerProgress,
  };
  const animatedRadius = OUTER_RADIUS * progress;
  const animatedImageRadius = animatedRadius * IMAGE_SCALE;

  return (
    <div className={className}>
      <style>
        {`
          @keyframes login-ring-spin {
            from {
              transform: rotate(0deg);
            }
            to {
              transform: rotate(360deg);
            }
          }

        `}
      </style>

      <div className="relative w-full">
        <h2
          className="relative z-10 text-center text-white font-black tracking-tight leading-none"
          style={{
            fontFamily: 'Inter Tight',
            fontWeight: 700,
            fontSize: '80px',
            lineHeight: '96px',
            letterSpacing: '0',
            whiteSpace: 'nowrap',
            textShadow: '0 0 25px rgba(255,255,255,0.06)',
          }}
        >
          {mainText}
        </h2>

        <div
          ref={circleContainerRef}
          className="absolute left-1/2 top-1/2 z-20 h-[300px] w-[300px]"
          onMouseEnter={handlePointerEnter}
          onMouseMove={handlePointerMove}
          onMouseLeave={handlePointerLeave}
          style={{
            transform: `translate3d(calc(-50% + ${centerOffset.x}px), calc(-50% + ${centerOffset.y}px), 0)`,
            willChange: 'transform',
          }}
        >
          <div
            className="absolute inset-0 pointer-events-none"
            style={{
              zIndex: 25,
            }}
          >
            <svg viewBox="0 0 300 300" width="300" height="300" aria-hidden="true">
              <defs>
                <clipPath id={expandingCircleClipId}>
                  <circle
                    cx={animatedCenter.x}
                    cy={animatedCenter.y}
                    r={animatedRadius}
                  />
                </clipPath>
              </defs>
              <image
                href="/loginlogo.png"
                x={animatedCenter.x - animatedImageRadius}
                y={animatedCenter.y - animatedImageRadius}
                width={animatedImageRadius * 2}
                height={animatedImageRadius * 2}
                preserveAspectRatio="xMidYMid meet"
                clipPath={`url(#${expandingCircleClipId})`}
              />
              <circle
                cx={animatedCenter.x}
                cy={animatedCenter.y}
                r={animatedRadius}
                fill="rgba(0,0,0,0.95)"
                stroke="none"
                clipPath={`url(#${expandingCircleClipId})`}
              />
              <image
                href="/loginlogo.png"
                x={animatedCenter.x - animatedImageRadius}
                y={animatedCenter.y - animatedImageRadius}
                width={animatedImageRadius * 2}
                height={animatedImageRadius * 2}
                preserveAspectRatio="xMidYMid meet"
                clipPath={`url(#${expandingCircleClipId})`}
              />
            </svg>
          </div>

          <svg
            viewBox="0 0 300 300"
            width="300"
            height="300"
            aria-hidden="true"
            style={{
              animation: 'login-ring-spin 6s linear infinite',
              transformOrigin: '50% 50%',
            }}
          >
            <defs>
              <path
                id="login-rotating-ring-path"
                d={`M 150,150 m -${RING_TEXT_RADIUS},0 a ${RING_TEXT_RADIUS},${RING_TEXT_RADIUS} 0 1,1 ${RING_TEXT_RADIUS * 2},0 a ${RING_TEXT_RADIUS},${RING_TEXT_RADIUS} 0 1,1 -${RING_TEXT_RADIUS * 2},0`}
              />
            </defs>

            <circle
              cx="150"
              cy="150"
              r={OUTER_RADIUS}
              fill="none"
              stroke="rgba(255,255,255,0.9)"
              strokeWidth="2"
            />

            <text
              fill="rgba(255,255,255,0.9)"
              fontSize="14"
              fontFamily="Inter Tight"
              letterSpacing="4"
              fontWeight="700"
            >
              <textPath href="#login-rotating-ring-path" startOffset="0%">
                {repeatedRingText}
              </textPath>
            </text>
          </svg>
        </div>
      </div>
    </div>
  );
};

export default RotatingLoginHeading;
