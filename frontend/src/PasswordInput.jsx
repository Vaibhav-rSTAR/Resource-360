import React,{useEffect,useRef,useState} from 'react';
import{Eye,EyeOff}from'lucide-react';

/* Reusable password field with a Show / Hide toggle (client-side visibility only).
   - Masked by default; visibility lives only in component state (never stored, logged or sent anywhere).
   - The toggle is a type="button" so it never submits the form or touches the value / validation.
   - Visibility resets to hidden when the form is reset, the value is cleared, or the field unmounts
     (screen closed, navigated away, page reloaded).
   Use it anywhere a password is entered: <PasswordInput value={pw} onChange={e=>setPw(e.target.value)} autoComplete="current-password"/> */
export default function PasswordInput({className='',inputClassName='',disabled,value,...inputProps}){
  const [visible,setVisible]=useState(false);
  const ref=useRef(null);
  useEffect(()=>{const form=ref.current?.form;if(!form)return;const hide=()=>setVisible(false);form.addEventListener('reset',hide);return()=>form.removeEventListener('reset',hide)},[]);
  useEffect(()=>{if(value==='')setVisible(false)},[value]);
  const label=visible?'Hide Password':'Show Password';
  return <span className={`pw-field ${className}`.trim()}>
    <input {...inputProps} ref={ref} value={value} disabled={disabled} className={inputClassName||undefined} type={visible?'text':'password'} autoCapitalize="off" autoCorrect="off" spellCheck={false}/>
    <button type="button" className="pw-toggle" onClick={()=>setVisible(v=>!v)} disabled={disabled}
      title={label} aria-label={label} aria-pressed={visible} aria-controls={inputProps.id}>
      {visible?<EyeOff size={16} aria-hidden="true"/>:<Eye size={16} aria-hidden="true"/>}
    </button>
  </span>;
}
