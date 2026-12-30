import { usePhonePhoto } from "../lib/image-upload";
import type { BuiltinAppId } from "../model/types";
import { APP_REGISTRY } from "../model/apps";

export function AppIconGraphic({ id, mini = false, source }: { id: BuiltinAppId; mini?: boolean; source?: string }) {
  const [image] = usePhonePhoto(`icon:${id}`, source);
  const app = APP_REGISTRY[id];
  const Icon = app.icon;
  const iconClass = "tone" in app ? "app-icon-box tone-alt" : "app-icon-box";
  return (
    <div className={mini ? "folder-mini-cell bg-surface-muted grid place-items-center" : iconClass}>
      {image
        ? <img src={image} alt="" draggable={false} className="w-full h-full object-cover rounded-[inherit]" />
        : <Icon size={mini ? 12 : 24} strokeWidth={1.75} />}
    </div>
  );
}
