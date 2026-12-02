type TickTime = { seconds: number };

type Sequence = {
  name: string;
  guid: { toString(): string };
  getEndTime(): Promise<TickTime>;
  getPlayerPosition(): Promise<TickTime>;
};

type EncoderManager = {
  exportSequence(
    sequence: Sequence, exportType: number, outputFile: string, presetFile: string, exportFull: boolean
  ): Promise<boolean>;
};

type Action = object;
type ProjectItem = { name: string };

type CompoundAction = {
  addAction(action: Action): void;
};

type Project = {
  guid: { toString(): string };
  getActiveSequence(): Promise<Sequence | null>;
  getInsertionBin(): Promise<ProjectItem | null>;
  getRootItem(): Promise<ProjectItem>;
  importFiles(paths: string[], suppressUI: boolean, target: ProjectItem, asNumberedStills: boolean): Promise<boolean>;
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
  FolderItem: { cast(item: ProjectItem): { getItems(): Promise<ProjectItem[]> } };
  ClipProjectItem: { cast(item: ProjectItem): { getMediaFilePath(): Promise<string> } };
  SequenceEditor: {
    getEditor(sequence: Sequence): {
      createInsertProjectItemAction(item: ProjectItem, time: TickTime, video: number, audio: number, limitShift: boolean): Action;
    };
  };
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
