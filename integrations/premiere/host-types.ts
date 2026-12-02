type TickTime = { seconds: number };

type Sequence = {
  name: string;
  getEndTime(): Promise<TickTime>;
};

type EncoderManager = {
  exportSequence(
    sequence: Sequence, exportType: number, outputFile: string, presetFile: string, exportFull: boolean
  ): Promise<boolean>;
};

type Action = object;

type CompoundAction = {
  addAction(action: Action): void;
};

type Project = {
  getActiveSequence(): Promise<Sequence | null>;
  lockedAccess(callback: () => void): void;
  executeTransaction(
    callback: (compound: CompoundAction) => void,
    label: string
  ): boolean;
};

type Marker = {
  getComments(): string;
};

type Markers = {
  getMarkers(filters: string[]): Marker[];
  createAddMarkerAction(
    name: string,
    type: string,
    start: TickTime,
    duration: TickTime,
    comments: string
  ): Action;
};

export type PremiereHost = {
  Constants: { ExportType: { IMMEDIATELY: number } };
  EncoderManager: {
    getManager(): EncoderManager;
    getExportFileExtension(sequence: Sequence, presetFilePath: string): Promise<string>;
  };
  Marker: { MARKER_TYPE_COMMENT: string };
  Project: {
    getActiveProject(): Promise<Project | null>;
  };
  Markers: {
    getMarkers(sequence: Sequence): Promise<Markers>;
  };
  TickTime: {
    createWithSeconds(seconds: number): TickTime;
  };
};
