import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Long from 'long';
import { Link } from 'react-router-dom';
import { commandManager } from '@/api/commands';
import { supportsSt3215Bus } from '@/devices/st3215-models';
import { FrameEntry } from '@/api/frame-parser';
import { useElementFullscreen } from '@/hooks/useElementFullscreen';
import { motors_mirroring, st3215, usbvideo } from '@/api/proto.js';
import { serverToLocal } from '@/api/timestamp-utils';
import { getLatencyBgColor, getLatencyTextColor } from '@/utils/color-utils';
import { isVideoSourceFresh } from '@/usbvideo/camera-source';
import RobotCameraView from '@/usbvideo/RobotCameraView';
import BusWebGLRenderer from '@/st3215/BusWebGLRenderer';
import CameraHudControls, { type CameraLayoutMode } from '@/usbvideo/CameraHudControls';
import MotorDataTable from '@/st3215/MotorDataTable';
import { ADDR_GOAL_POSITION, getMotorPosition } from '@/st3215/motor-parser';

interface LatencyReading {
  timestamp: number;
  latency: number;
}

interface LatencyStats {
  avg: number;
  min: number;
  max: number;
}

const MIN_CALIBRATED_RANGE = 100;
const WEB_CONTROL_STORAGE_TTL_MS = 60_000;
const WEB_CONTROL_MIRROR_IGNORE_AFTER_LOCAL_REQUEST_MS = 5_000;
const WEB_CONTROL_MIRROR_CONFIRM_MS = 800;

type RobotViewMode = 'model' | 'camera';
type CameraFitMode = 'contain' | 'cover';

type ActiveVideoSource = {
  id: string;
  label: string;
  shortLabel: string;
  data: usbvideo.IRxEnvelope;
  queueId: string;
};

interface BusCardProps {
  bus: st3215.InferenceState.IBusState;
  busIndex: number;
  videoSources?: FrameEntry<usbvideo.IRxEnvelope>[];
  allBuses?: st3215.InferenceState.IBusState[] | null;
  mirroringState?: motors_mirroring.IInferenceState;
}

const BusCard: React.FC<BusCardProps> = ({
  bus,
  busIndex,
  videoSources,
  allBuses,
  mirroringState,
}) => {
  const latencyHistoryRef = useRef<Map<string, LatencyReading[]>>(new Map());
  const hasPrimaryVideoSourcePreferenceRef = useRef(false);
  const lastWebControlRequestMsRef = useRef(0);
  const mirrorSeenWhileWebControlAtRef = useRef<number | null>(null);
  const [primaryVideoSourceId, setPrimaryVideoSourceId] = useState<string | null>(null);
  const [secondaryVideoSourceId, setSecondaryVideoSourceId] = useState<string | null>(null);
  const [viewMode, setViewMode] = useState<RobotViewMode>('model');
  const [cameraLayout, setCameraLayout] = useState<CameraLayoutMode>('pip');
  const [primaryCameraFit, setPrimaryCameraFit] = useState<CameraFitMode>('contain');
  const [secondaryCameraFit, setSecondaryCameraFit] = useState<CameraFitMode>('contain');
  const [showCameraMotorData, setShowCameraMotorData] = useState(false);
  const [isWebControlled, setIsWebControlled] = useState(false);
  const cameraContentRef = useRef<HTMLDivElement>(null);
  const {
    isFullscreen: isCameraFullscreen,
    toggleFullscreen: toggleCameraFullscreen,
    exitFullscreen: exitCameraFullscreen,
  } = useElementFullscreen(cameraContentRef);
  const busSerialNumber = bus.bus?.serialNumber ?? null;
  const webControlledStorageKey = busSerialNumber
    ? `station-viewer:web-controlled:${busSerialNumber}`
    : null;

  const activeVideoSources = useMemo(() => {
    const nowMs = Date.now();

    const sources: ActiveVideoSource[] = [
      ...(videoSources ?? []).filter((entry) => isVideoSourceFresh(entry, nowMs)).map((entry) => ({
        id: entry.data.camera?.uniqueId || entry.queueId,
        label: `${entry.data.camera?.deviceNumber ?? 'USB'} (${entry.data.camera?.uniqueId ?? 'unknown'})`,
        shortLabel: entry.data.camera?.deviceNumber !== undefined
          ? String(entry.data.camera.deviceNumber)
          : 'Camera',
        data: entry.data,
        queueId: entry.queueId,
      })),
    ];

    return sources;
  }, [videoSources]);

  const activeVideoSourceIds = useMemo(
    () => activeVideoSources.map((entry) => entry.id),
    [activeVideoSources],
  );
  const firstActiveVideoSourceId = activeVideoSourceIds[0] ?? null;

  const currentMirror = mirroringState?.mirroring?.find((m) =>
    m.targets?.some((t) => t.id?.uniqueId === busSerialNumber),
  );

  const setWebControlledState = useCallback((nextState: boolean) => {
    setIsWebControlled(nextState);
    if (webControlledStorageKey) {
      if (!nextState) {
        sessionStorage.removeItem(webControlledStorageKey);
        return;
      }

      sessionStorage.setItem(
        webControlledStorageKey,
        JSON.stringify({
          enabled: true,
          timestamp: Date.now(),
        }),
      );
    }
  }, [webControlledStorageKey]);

  useEffect(() => {
    if (primaryVideoSourceId && !activeVideoSourceIds.includes(primaryVideoSourceId)) {
      setPrimaryVideoSourceId(null);
      hasPrimaryVideoSourcePreferenceRef.current = false;
    }

    if (
      !primaryVideoSourceId &&
      firstActiveVideoSourceId &&
      !hasPrimaryVideoSourcePreferenceRef.current
    ) {
      setPrimaryVideoSourceId(firstActiveVideoSourceId);
    }

    if (
      secondaryVideoSourceId &&
      (!activeVideoSourceIds.includes(secondaryVideoSourceId) || secondaryVideoSourceId === primaryVideoSourceId)
    ) {
      setSecondaryVideoSourceId(null);
    }
  }, [
    activeVideoSourceIds,
    firstActiveVideoSourceId,
    primaryVideoSourceId,
    secondaryVideoSourceId,
  ]);

  useEffect(() => {
    if (!webControlledStorageKey) {
      setIsWebControlled(false);
      return;
    }

    const persistedValue = sessionStorage.getItem(webControlledStorageKey);
    if (!persistedValue) {
      setIsWebControlled(false);
      return;
    }

    try {
      const parsedValue = JSON.parse(persistedValue) as { enabled?: boolean; timestamp?: number };
      const isFresh = typeof parsedValue.timestamp === 'number'
        && Date.now() - parsedValue.timestamp <= WEB_CONTROL_STORAGE_TTL_MS;
      const isEnabled = parsedValue.enabled === true && isFresh;

      setIsWebControlled(isEnabled);
      if (!isEnabled) {
        sessionStorage.removeItem(webControlledStorageKey);
      }
    } catch {
      setIsWebControlled(false);
      sessionStorage.removeItem(webControlledStorageKey);
    }
  }, [webControlledStorageKey]);

  useEffect(() => {
    if (!isWebControlled) {
      mirrorSeenWhileWebControlAtRef.current = null;
      return;
    }

    if (!currentMirror) {
      mirrorSeenWhileWebControlAtRef.current = null;
      return;
    }

    const nowMs = Date.now();
    const isTooSoonAfterLocalRequest =
      nowMs - lastWebControlRequestMsRef.current < WEB_CONTROL_MIRROR_IGNORE_AFTER_LOCAL_REQUEST_MS;

    if (isTooSoonAfterLocalRequest) {
      mirrorSeenWhileWebControlAtRef.current = null;
      return;
    }

    if (mirrorSeenWhileWebControlAtRef.current === null) {
      mirrorSeenWhileWebControlAtRef.current = nowMs;
      return;
    }

    const hasPersistentMirrorWhileWebControl =
      nowMs - mirrorSeenWhileWebControlAtRef.current >= WEB_CONTROL_MIRROR_CONFIRM_MS;

    if (!hasPersistentMirrorWhileWebControl) {
      return;
    }

    mirrorSeenWhileWebControlAtRef.current = null;
    setWebControlledState(false);
  }, [currentMirror, isWebControlled, setWebControlledState]);

  const handleSwapVideoSources = useCallback(() => {
    if (!primaryVideoSourceId || !secondaryVideoSourceId) {
      return;
    }

    setPrimaryVideoSourceId(secondaryVideoSourceId);
    setSecondaryVideoSourceId(primaryVideoSourceId);
    hasPrimaryVideoSourcePreferenceRef.current = true;
  }, [primaryVideoSourceId, secondaryVideoSourceId]);

  const handleControlSourceChange = useCallback(async (sourceBusSerial: string | null) => {
    if (!busSerialNumber) {
      return;
    }

    if (sourceBusSerial === 'web-controlled') {
      const target: motors_mirroring.IMirroringBus = {
        type: motors_mirroring.BusType.MBT_ST3215,
        uniqueId: busSerialNumber,
      };

      await commandManager.sendMirroringCommand({
        type: motors_mirroring.CommandType.CT_STOP_MIRROR,
        source: target,
      });

      // Freeze all motors by sending their current positions
      if (bus.motors) {
        const commands = [];
        for (const motor of bus.motors) {
          if (motor.id !== null && motor.id !== undefined && motor.state) {
            const currentPosition = getMotorPosition(motor.state);

            // Send command to set motor to its current position (freeze it)
            const command = st3215.Command.create({
              targetBusSerial: busSerialNumber,
              write: {
                motorId: motor.id,
                address: ADDR_GOAL_POSITION,
                value: new Uint8Array([
                  currentPosition & 0xff,
                  (currentPosition >> 8) & 0xff,
                ]),
              },
            });
            commands.push(command);
          }
        }
        if (commands.length > 0) {
          await commandManager.sendSt3215Commands(commands);
        }
      }

      lastWebControlRequestMsRef.current = Date.now();
      setWebControlledState(true);
      return;
    }

    const target: motors_mirroring.IMirroringBus = {
      type: motors_mirroring.BusType.MBT_ST3215,
      uniqueId: busSerialNumber,
    };

    if (sourceBusSerial) {
      const source: motors_mirroring.IMirroringBus = {
        type: motors_mirroring.BusType.MBT_ST3215,
        uniqueId: sourceBusSerial,
      };
      await commandManager.sendMirroringCommand({
        type: motors_mirroring.CommandType.CT_START_MIRROR,
        source: source,
        targets: [target],
      });
      setWebControlledState(false);
    } else {
      await commandManager.sendMirroringCommand({
        type: motors_mirroring.CommandType.CT_STOP_MIRROR,
        source: target,
      });
      setWebControlledState(false);
    }
  }, [bus.motors, busSerialNumber, setWebControlledState]);

  // Function to calculate moving average for latency (15 second window)
  const getMovingAverageLatency = (
    key: string,
    currentLatency: number,
  ): LatencyStats => {
    const now = Date.now();
    // Clamp to prevent negative values
    const validLatency = Math.max(0, currentLatency);

    const history = latencyHistoryRef.current.get(key) || [];

    // Add current reading
    history.push({ timestamp: now, latency: validLatency });

    // Filter to keep only last 15 seconds
    const filtered = history.filter((h) => now - h.timestamp <= 15000);
    latencyHistoryRef.current.set(key, filtered);

    // Calculate statistics
    if (filtered.length === 0) {
      return { avg: validLatency, min: validLatency, max: validLatency };
    }

    const latencies = filtered.map((h) => h.latency);
    const sum = latencies.reduce((acc, l) => acc + l, 0);

    return {
      avg: sum / filtered.length,
      min: Math.min(...latencies),
      max: Math.max(...latencies),
    };
  };

  const adjustedBusStamp = bus.monotonicStampNs
    ? serverToLocal(Long.fromValue(bus.monotonicStampNs))
    : null;
  const now = Date.now();
  const busLatency = adjustedBusStamp
    ? now - adjustedBusStamp.toNumber() / 1e6
    : 0;
  const busLatencyAvg = getMovingAverageLatency(`bus-${busIndex}`, busLatency);

  const hasMotors = (bus.motors?.length ?? 0) > 0;
  const hasUnfrozenMotor =
    hasMotors && bus.motors!.some((motor) => motor.rangeFreezed !== true);
  const hasNarrowRange =
    hasMotors &&
    bus.motors!.some(
      (motor) =>
        (motor.rangeMax ?? 0) - (motor.rangeMin ?? 0) < MIN_CALIBRATED_RANGE,
    );
  const needsCalibration = hasMotors && (hasUnfrozenMotor || hasNarrowRange);
  const canRender3d = supportsSt3215Bus(bus);
  const canShowCamera = activeVideoSources.length > 0;

  useEffect(() => {
    if (!canShowCamera && viewMode === 'camera') {
      setViewMode('model');
    }
  }, [canShowCamera, viewMode]);

  const controlSourceWidthClass = viewMode === "camera" ? "w-[170px]" : "max-w-[180px]";
  const selectControlClass = "block h-9 min-w-0 rounded-md border border-border-subtle bg-surface-secondary pl-3 pr-10 text-sm text-text-primary focus:border-accent-success-deep focus:outline-none focus:ring-accent-success-deep";

  useEffect(() => {
    if (viewMode === "camera") {
      return;
    }

    void exitCameraFullscreen();
  }, [exitCameraFullscreen, viewMode]);

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-col border border-border-default rounded-lg bg-surface-primary/50">
      {/* Title Bar */}
      <div className="bg-surface-secondary/50 px-4 py-2 rounded-t-lg flex flex-col gap-2 border-b border-border-default items-start">
        <div className="flex w-full flex-wrap items-center gap-2">
          <span className="font-bold text-lg text-accent-data">
            #{bus.bus?.serialNumber}
          </span>
          {/* Robo Busters: 3D/Kamera-Umschalter entfernt – alle Kameras stehen rechts in der Kamera-Spalte */}
          <select
            value={
              isWebControlled
                ? "web-controlled"
                : (currentMirror?.source?.id?.uniqueId ?? "")
            }
            onChange={(e) => handleControlSourceChange(e.target.value || null)}
            disabled={!busSerialNumber}
            className={`${selectControlClass} ${controlSourceWidthClass} disabled:cursor-not-allowed disabled:opacity-60`}
          >
            <option value="">(Self-controlled)</option>
            <option value="web-controlled">(Web-controlled)</option>
            {allBuses?.map((sourceBus) => {
              if (
                !sourceBus.bus?.serialNumber ||
                sourceBus.bus.serialNumber === bus.bus?.serialNumber
              ) {
                return null;
              }
              return (
                <option
                  key={sourceBus.bus.serialNumber}
                  value={sourceBus.bus.serialNumber}
                  title={`#${sourceBus.bus.serialNumber}`}
                >
                  #{sourceBus.bus.serialNumber}
                </option>
              );
            })}
          </select>
          {/* Robo Busters: Kamera-Auswahl entfernt */}
        </div>
        <div className="flex items-center gap-4 text-sm">
          <div className="flex items-center gap-1.5">
            <span className="text-text-muted">Port:</span>
            <span className="text-accent-data">{bus.bus?.portName || "N/A"}</span>
          </div>
          <span className={`${getLatencyTextColor(busLatency)}`}>
            {busLatencyAvg.avg < 1000
              ? `${busLatencyAvg.avg.toFixed(0)}ms`
              : `${(busLatencyAvg.avg / 1000).toFixed(1)}s`}
          </span>
          <span
            className={`w-3 h-3 rounded-full ${getLatencyBgColor(busLatency, false)}`}
          ></span>
        </div>
      </div>

      {/* Content */}
      <div
        ref={cameraContentRef}
        className={`relative ${isCameraFullscreen ? "h-screen bg-black" : "h-[55svh] min-h-[24rem] xl:h-auto xl:min-h-0 xl:flex-1"}`}
      >
        {viewMode === "camera" ? (
          <>
            <RobotCameraView
              primaryVideoSourceId={primaryVideoSourceId}
              secondaryVideoSourceId={secondaryVideoSourceId}
              bus={bus}
              busIndex={busIndex}
              showMotorData={showCameraMotorData}
              showCalibrateButton={true}
              needsCalibration={needsCalibration}
              isWebControlled={isWebControlled}
              cameraLayout={cameraLayout}
              primaryCameraFit={primaryCameraFit}
              secondaryCameraFit={secondaryCameraFit}
              onPrimaryCameraFitToggle={() => setPrimaryCameraFit((fit) => (fit === "contain" ? "cover" : "contain"))}
              onSecondaryCameraFitToggle={() => setSecondaryCameraFit((fit) => (fit === "contain" ? "cover" : "contain"))}
            />
            <CameraHudControls
              cameraLayout={cameraLayout}
              hasMotors={hasMotors}
              showMotorData={showCameraMotorData}
              isFullscreen={isCameraFullscreen}
              canSwapCameras={Boolean(primaryVideoSourceId && secondaryVideoSourceId)}
              onCameraLayoutChange={setCameraLayout}
              onSwapCameras={handleSwapVideoSources}
              onToggleMotorData={() => setShowCameraMotorData((prev) => !prev)}
              onToggleFullscreen={toggleCameraFullscreen}
            />
          </>
        ) : canRender3d ? (
          <BusWebGLRenderer
            busSerialNumber={bus.bus?.serialNumber}
            bus={bus}
            busIndex={busIndex}
            showMotorData={true}
            selectedVideoSourceId={null}
            showCalibrateButton={true}
            needsCalibration={needsCalibration}
            isWebControlled={isWebControlled}
          />
        ) : (
          <>
            <div className="absolute inset-0 p-4 flex flex-col items-center justify-center bg-surface-primary/20">
              <p className="text-accent-warning mb-4 text-center">
                {(bus.motors?.length || 0) === 0 ? (
                  <>No motors connected to this bus.</>
                ) : (
                  <>
                    3D model visualization is only available for registered
                    device modules.
                    <br />
                    This bus has {bus.motors?.length} motor
                    {bus.motors?.length === 1 ? "" : "s"}.
                    {bus.motors?.length === 1 && (
                      <>
                        <br />
                        Single motor control uses the raw 0-4095 servo range.
                      </>
                    )}
                  </>
                )}
              </p>
              <div className="flex gap-4">
                {(bus.motors?.length || 0) > 1 && (
                  <Link
                    to="/st3215-bus-calibration"
                    state={{ bus }}
                    className={`px-4 py-2 rounded text-base font-bold transition-colors bg-accent-success-bg text-text-primary hover:bg-accent-success-deep ${needsCalibration ? "ring-4 ring-accent-success-deep/50 scale-110" : ""}`}
                  >
                    Calibrate
                  </Link>
                )}
                {bus.motors?.length === 1 && (
                  <Link
                    to={`/st3215-bind-motors`}
                    state={{ bus }}
                    className="bg-accent-info-bg hover:bg-accent-info-deep px-4 py-2 rounded text-text-primary transition-colors"
                    title="Configure motor ID"
                  >
                    Configure Motor ID
                  </Link>
                )}
              </div>
            </div>
            <div className="absolute inset-0 pointer-events-none">
              <div className="pointer-events-auto">
                <MotorDataTable
                  bus={bus}
                  busIndex={busIndex}
                  isWebControlled={isWebControlled}
                />
              </div>
            </div>
          </>
        )}
      </div>
    </div>
  );
};

export default BusCard;
