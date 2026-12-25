import { usePhonePhoto } from "../lib/image-upload";
import type { BuiltinAppId } from "../model/types";
import { APP_REGISTRY } from "../model/apps";

export function AppIconGraphic({ id, size = 24, source }: { id: BuiltinAppId; size?: number; source?: string }) {
  const [image] = usePhonePhoto(`icon:${id}`, source);
  if (image) return <img src={image} alt="" draggable={false} className="w-full h-full object-cover rounded-[inherit]" />;
  const Icon = APP_REGISTRY[id].icon;
  return <Icon size={size} strokeWidth={1.75} />;
}
