import { useEffect, useRef } from "react";
import type { ReactNode } from "react";
import { post } from "../api";

// Viewport exposure is distinct from a response being fetched or prefetched.
export default function ObservedRecommendation({receipt, endpoint="/api/research/observation", children}: {
  receipt?:string; endpoint?:string; children:ReactNode
}) {
  const ref=useRef<HTMLDivElement>(null);
  const sent=useRef<string>();
  useEffect(()=>{
    if(!receipt||!ref.current)return;
    const node=ref.current;
    let visible=false, pending=false;
    const report=()=>{
      if(!visible||document.visibilityState!=="visible"||sent.current===receipt||pending)return;
      pending=true;
      void post(endpoint,{receipt,kind:"shown"}).then(()=>{sent.current=receipt;}).catch(()=>{}).finally(()=>{pending=false;});
    };
    const observer=new IntersectionObserver(entries=>{visible=entries.some(e=>e.isIntersecting);report();},{threshold:0.1});
    observer.observe(node);document.addEventListener("visibilitychange",report);
    return ()=>{observer.disconnect();document.removeEventListener("visibilitychange",report);};
  },[receipt,endpoint]);
  return <div ref={ref} onClickCapture={e=>{
    if(receipt&&(e.target as HTMLElement).closest("button,a"))
      void post(endpoint,{receipt,kind:"clicked"}).catch(()=>{});
  }}>{children}</div>;
}
