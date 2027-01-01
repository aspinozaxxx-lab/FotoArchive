'use strict';
function editAccount(create){
  if(!profile||create&&!profile.owner)return;
  const form=$('accountForm'),first=profile.needs_change;
  $('settings').close();
  if(diskBusy()){notify('Сначала приостановите загрузку папки');return}
  form.reset();
  form.dataset.task=create?'users':'password';
  $('newNameLabel').hidden=$('folderLabel').hidden=!create;
  $('newName').required=$('archiveDir').required=create;
  $('accountTitle').textContent=create?'Новый архив':first?'Задайте личный пароль':'Смена пароля';
  $('currentLabel').textContent=create?'Пароль владельца':first?'Временный пароль':'Текущий пароль';
  $('nextLabel').textContent=create?'Пароль нового пользователя':'Новый пароль';
  if(create)$('newPassword').minLength=6;
  else $('newPassword').removeAttribute('minlength');
  $('newPassword').placeholder=create?'От 6 символов':'';
  $('accountSubmit').textContent=create?'Создать архив':'Сменить пароль';
  $('accountError').textContent='';
  $('gate').hidden=true;
  $('credentials').showModal();
}
$('newPassword').oninput=()=>{
  const length=$('newPassword').value.length;
  $('accountError').textContent=$('accountForm').dataset.task==='users'&&length&&length<12?
    'Временный пароль. При первом входе его нужно будет сменить.':'';
};
$('accountForm').onsubmit=async e=>{
  e.preventDefault();
  const task=e.currentTarget.dataset.task,create=task==='users';
  const data={current_password:$('currentPassword').value,new_password:$('newPassword').value};
  if(create)Object.assign(data,{user:$('newName').value.trim(),folder:$('archiveDir').value.trim()});
  const error=$('accountError');
  if(!data.new_password.trim()){error.textContent='Пароль не может быть пустым';return}
  if(data.new_password!==$('againPassword').value){error.textContent='Пароли не совпадают';return}
  if(!create&&data.new_password===data.current_password){error.textContent='Новый пароль совпадает с текущим';return}
  $('accountSubmit').disabled=true;
  try{
    const reply=await request('/api/'+task,data);
    if(create){
      $('credentials').close();
      notify('Создан архив · '+reply.user);
    }else{
      profile=reply;
      location.reload();
    }
  }catch(err){
    error.textContent=({'400':create?'Проверьте имя, папку и длину пароля':'Проверьте новый пароль','403':'Проверьте текущий пароль',
      '409':'Имя или папка уже заняты','429':'Повторите через пять минут'})[err.message]||'Изменения не сохранены';
  }finally{$('accountSubmit').disabled=false}
};
$('changePassword').onclick=()=>editAccount(false);
$('addUser').onclick=()=>editAccount(true);
$('closeAccount').onclick=()=>$('credentials').close();
$('credentials').onclose=()=>{
  $('accountForm').reset();
  if(profile?.needs_change)$('logout').click();
};
