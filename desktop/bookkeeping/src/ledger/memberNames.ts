import { createContext, useContext } from 'react';
import type { MemberId } from '../types/ledger';

export const defaultMemberNames = { lan: '用户', peter: '角色' };
export const MemberNamesContext = createContext<Record<MemberId, string>>(defaultMemberNames);
export const useMemberNames = () => useContext(MemberNamesContext);
