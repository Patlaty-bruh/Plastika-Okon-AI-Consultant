import { avatarLetter, avatarTone } from '../../utils/format';

interface AvatarProps {
  name: string;
  size?: number;
}

export function Avatar({ name, size }: AvatarProps) {
  const style = size ? { width: size, height: size } : undefined;
  return (
    <span className={`avatar avatar-tone-${avatarTone(name)}`} style={style}>
      {avatarLetter(name)}
    </span>
  );
}
