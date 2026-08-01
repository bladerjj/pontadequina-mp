import os
import random
import math
from aiohttp import web
import socketio

sio = socketio.AsyncServer(async_mode='aiohttp', cors_allowed_origins='*')
app = web.Application()
sio.attach(app)

class Domino:
    def __init__(self, left: int, right: int):
        self.left = left
        self.right = right

    def flip(self):
        self.left, self.right = self.right, self.left

    def is_double(self) -> bool:
        return self.left == self.right

    def total(self) -> int:
        return self.left + self.right

    def matches(self, v: int) -> bool:
        return self.left == v or self.right == v

    def to_dict(self):
        return {"left": self.left, "right": self.right}


class Player:
    def __init__(self, sid: str, name: str, is_bot: bool, team: int, player_id: str = None):
        self.id = sid  # Socket ID
        self.name = name
        self.is_bot = is_bot
        self.hand = []
        self.team = team
        self.connected = True
        self.passed = False
        self.player_id = player_id if player_id else sid


rooms = {}


class GameRoom:
    def __init__(self, room_id: str, name: str, mode: int, target_score: int, start_with_d6: bool, owner_id: str, password: str = ""):
        self.id = room_id
        self.name = name
        self.mode = mode
        self.target_score = target_score
        self.start_with_d6 = start_with_d6
        self.owner_id = owner_id
        self.password = password
        self.players = [None] * mode
        self.deck = []
        self.table = []
        self.stock = []

        self.turn_idx = 0
        self.l_idx = 0
        self.r_idx = 0

        self.team_scores = [0, 0]
        self.team_round_scores = [0, 0]

        self.match_count = 0
        self.match_history = []

        self.round_winner = None
        self.round_summary = None
        self.must_play_66 = False
        self.game_started = False

        self.blocked_numbers = {}
        self.bot_counter = 1

    async def log(self, msg: str, score: bool = False):
        await sio.emit("log", {"msg": msg, "score": score}, room=self.id)

    async def broadcast_state(self):
        for p in self.players:
            if p and p.connected and not p.is_bot:
                await sio.emit("gameState", self.get_state_for(p.id), to=p.id)

    def add_player(self, sid: str, name: str, is_bot: bool = False, target_slot: int = None, player_id: str = None) -> bool:
        if target_slot is not None and 0 <= target_slot < self.mode and self.players[target_slot] is None:
            slot = target_slot
        else:
            empty_idx = next((i for i, p in enumerate(self.players) if p is None), -1)
            if empty_idx == -1:
                return False
            slot = empty_idx

        team = slot % 2
        self.players[slot] = Player(sid, name, is_bot, team, player_id)
        return True

    def remove_player(self, sid: str):
        for i, p in enumerate(self.players):
            if p and p.id == sid:
                self.players[i] = None
                break

    def add_bot(self, target_slot: int = None):
        used_numbers = set()
        for p in self.players:
            if p and p.is_bot and p.name.startswith("CPU "):
                try:
                    num = int(p.name.split("CPU ")[1])
                    used_numbers.add(num)
                except ValueError:
                    pass
        num = 1
        while num in used_numbers:
            num += 1

        self.add_player(f"bot-{self.bot_counter}", f"CPU {num}", is_bot=True, target_slot=target_slot)
        self.bot_counter += 1

    def move_player(self, player_id: str, new_slot: int) -> bool:
        if self.game_started:
            return False
        current_slot = next((i for i, p in enumerate(self.players) if p and p.id == player_id), -1)
        if current_slot == -1 or new_slot < 0 or new_slot >= self.mode or self.players[new_slot] is not None:
            return False

        player = self.players[current_slot]
        player.team = new_slot % 2
        self.players[new_slot] = player
        self.players[current_slot] = None
        return True

    def remove_bot(self, slot: int):
        if 0 <= slot < len(self.players) and self.players[slot] and self.players[slot].is_bot:
            self.players[slot] = None

    async def start_game(self):
        if any(p is None for p in self.players):
            return {"error": "Sala não está cheia"}
        self.game_started = True
        self.team_scores = [0, 0]
        await self.start_round()
        return {"success": True}

    async def start_round(self):
        self.deck = []
        for i in range(7):
            for j in range(i, 7):
                self.deck.append(Domino(i, j))
        random.shuffle(self.deck)

        self.table = []
        self.l_idx = 0
        self.r_idx = 0
        self.must_play_66 = False
        self.team_round_scores = [0, 0]

        prev_winner = self.round_winner
        self.round_winner = None
        self.round_summary = None
        self.blocked_numbers = {}

        for p in self.players:
            if p:
                p.hand = [self.deck.pop(0) for _ in range(7)]
                p.passed = False
                self.blocked_numbers[p.id] = set()

        self.stock = self.deck

        if self.mode == 4 and self.start_with_d6 and self.team_scores[0] == 0 and self.team_scores[1] == 0:
            p_idx_66 = next((i for i, p in enumerate(self.players) if p and any(d.left == 6 and d.right == 6 for d in p.hand)), -1)
            if p_idx_66 != -1:
                self.turn_idx = p_idx_66
                self.must_play_66 = True
            else:
                self.turn_idx = 0
        else:
            if prev_winner:
                w_idx = next((i for i, p in enumerate(self.players) if p and p.id == prev_winner), 0)
                self.turn_idx = w_idx
            else:
                self.turn_idx = 0

        curr_p = self.players[self.turn_idx]
        await self.log(f"🎮 Nova rodada! A vez é de {curr_p.name if curr_p else 'Jogador'}.")
        await self.trigger_bot_turn()

    def can_play(self, p: Domino) -> bool:
        if self.must_play_66 and len(self.table) == 0:
            return p.left == 6 and p.right == 6
        if len(self.table) == 0:
            return True
        return p.matches(self.table[0].left) or p.matches(self.table[-1].right)

    def get_pos(self, p: Domino):
        if len(self.table) == 0:
            return ["any"]
        pos = []
        if p.matches(self.table[0].left):
            pos.append("left")
        if p.matches(self.table[-1].right):
            pos.append("right")
        return pos

    def has_play(self, hand) -> bool:
        return any(self.can_play(p) for p in hand)

    def is_locked(self) -> bool:
        if len(self.table) == 0:
            return False
        l_end = self.table[0].left
        r_end = self.table[-1].right
        if l_end != r_end:
            return False
        count = sum(1 for p in self.table if p.left == l_end or p.right == l_end)
        return count == 7

    def on_draw_or_pass(self, player_id: str):
        if not self.table:
            return
        ends = [self.table[0].left, self.table[-1].right]
        if player_id not in self.blocked_numbers:
            self.blocked_numbers[player_id] = set()
        for n in ends:
            self.blocked_numbers[player_id].add(n)

    def on_play(self, player_id: str, p: Domino):
        if player_id in self.blocked_numbers:
            self.blocked_numbers[player_id].discard(p.left)
            self.blocked_numbers[player_id].discard(p.right)

    async def play_piece(self, player_id: str, piece_data: dict, pos: str):
        curr_player = self.players[self.turn_idx]
        if not curr_player or curr_player.id != player_id:
            return {"error": "Não é sua vez"}

        piece_idx = next((i for i, d in enumerate(curr_player.hand) if (d.left == piece_data["left"] and d.right == piece_data["right"]) or (d.left == piece_data["right"] and d.right == piece_data["left"])), -1)

        if piece_idx == -1:
            return {"error": "Peça não está na mão"}

        p = curr_player.hand[piece_idx]
        if not self.can_play(p):
            return {"error": "Jogada inválida"}

        if self.must_play_66 and p.left == 6 and p.right == 6:
            self.must_play_66 = False

        for pl in self.players:
            if pl:
                pl.passed = False

        self.on_play(player_id, p)
        await self.log(f"▶️ {curr_player.name} jogou {p.left}-{p.right}.")

        if len(self.table) == 0:
            self.table.append(p)
            self.l_idx = 0
            self.r_idx = 0
        else:
            if pos == "left":
                if p.right != self.table[0].left:
                    p.flip()
                self.table.insert(0, p)
                self.l_idx += 1
            else:
                if p.left != self.table[-1].right:
                    p.flip()
                self.table.append(p)
                self.r_idx += 1

        curr_player.hand.pop(piece_idx)
        await self.check_pts(curr_player.team, curr_player.name)

        if len(curr_player.hand) == 0:
            await self.end_round(player_id)
            return {"success": True, "ended": True}

        if self.is_locked():
            await self.end_closed_round(player_id)
            return {"success": True, "ended": True}

        await self.next_turn()
        return {"success": True}

    async def check_pts(self, team: int, player_name: str):
        if len(self.table) == 0:
            return
        l = self.table[0]
        r = self.table[-1]
        pts = 0
        if len(self.table) == 1:
            pts = l.total()
        else:
            pts = (l.total() if l.is_double() else l.left) + (r.total() if r.is_double() else r.right)

        if pts > 0 and pts % 5 == 0:
            pts_div = pts // 5
            self.team_round_scores[team] += pts_div
            await self.log(f"⭐ {player_name} fez {pts_div} pontos ({pts})!", score=True)

    async def draw_piece(self, player_id: str):
        curr_player = self.players[self.turn_idx]
        if not curr_player or curr_player.id != player_id:
            return
        if self.mode == 4 or len(self.stock) == 0:
            return

        drawn = self.stock.pop(0)
        curr_player.hand.append(drawn)
        await self.log(f"🔄 {curr_player.name} comprou uma peça.")
        self.on_draw_or_pass(player_id)

    async def pass_turn(self, player_id: str):
        curr_player = self.players[self.turn_idx]
        if not curr_player or curr_player.id != player_id:
            return

        if self.has_play(curr_player.hand) or (self.mode == 2 and len(self.stock) > 0):
            return

        curr_player.passed = True
        await self.log(f"🛑 {curr_player.name} passou a vez.")
        self.on_draw_or_pass(player_id)

        if all(p is None or p.passed for p in self.players):
            await self.end_closed_round()
            return

        await self.next_turn()

    async def next_turn(self):
        for _ in range(self.mode):
            self.turn_idx = (self.turn_idx + 1) % self.mode
            if self.players[self.turn_idx] is not None:
                break
        await self.broadcast_state()
        await self.trigger_bot_turn()

    async def end_round(self, winner_id: str):
        w_team = next((p.team for p in self.players if p and p.id == winner_id), -1)
        op_team = 1 if w_team == 0 else 0

        op_sum = sum(sum(d.total() for d in p.hand) for p in self.players if p and p.team == op_team)
        bonus = op_sum // 5
        self.team_round_scores[w_team] += bonus

        self.team_scores[0] += self.team_round_scores[0]
        self.team_scores[1] += self.team_round_scores[1]

        self.round_winner = winner_id
        winner_p = next((p for p in self.players if p and p.id == winner_id), None)
        winner_name = winner_p.name if winner_p else "Desconhecido"

        self.round_summary = {
            "type": "batida",
            "winnerTeam": w_team,
            "winnerName": winner_name,
            "opSum": op_sum,
            "bonus": bonus,
        }

        await self.log(f"🎉 {winner_name} bateu e venceu a rodada! (Bônus: {bonus} pts)", score=True)

    async def end_closed_round(self, locked_by: str = None):
        sum0 = sum(sum(d.total() for d in p.hand) for p in self.players if p and p.team == 0)
        sum1 = sum(sum(d.total() for d in p.hand) for p in self.players if p and p.team == 1)

        w_team = 0 if sum0 <= sum1 else 1
        op_sum = sum1 if w_team == 0 else sum0
        bonus = op_sum // 5
        self.team_round_scores[w_team] += bonus

        self.team_scores[0] += self.team_round_scores[0]
        self.team_scores[1] += self.team_round_scores[1]

        if sum0 <= sum1:
            winner = next((p for p in self.players if p and p.team == 0), None)
            if winner:
                self.round_winner = winner.id
            winner_team_name = "Time 1"
        else:
            winner = next((p for p in self.players if p and p.team == 1), None)
            if winner:
                self.round_winner = winner.id
            winner_team_name = "Time 2"

        if locked_by:
            self.round_winner = locked_by

        self.round_summary = {
            "type": "fechado",
            "lockedBy": locked_by,
            "winnerTeam": w_team,
            "sum0": sum0,
            "sum1": sum1,
            "opSum": op_sum,
            "bonus": bonus,
        }

        await self.log(f"🔒 Jogo fechado! {winner_team_name} vence a rodada. (Bônus: {bonus} pts)", score=True)

    def get_state_for(self, player_id: str):
        players_data = []
        for p in self.players:
            if not p:
                players_data.append(None)
            else:
                players_data.append({
                    "id": p.id,
                    "name": p.name,
                    "team": p.team,
                    "isBot": p.is_bot,
                    "connected": p.connected,
                    "handCount": len(p.hand),
                    "isMe": p.id == player_id,
                    "hand": [d.to_dict() for d in p.hand] if (p.id == player_id or self.round_winner) else [],
                })

        return {
            "roomId": self.id,
            "roomName": self.name,
            "mode": self.mode,
            "targetScore": self.target_score if self.target_score != math.inf else None,
            "turnIdx": self.turn_idx,
            "lIdx": self.l_idx,
            "rIdx": self.r_idx,
            "players": players_data,
            "table": [d.to_dict() for d in self.table],
            "stockCount": len(self.stock),
            "teamScores": self.team_scores,
            "teamRoundScores": self.team_round_scores,
            "matchHistory": self.match_history,
            "roundWinner": self.round_winner,
            "roundSummary": self.round_summary,
            "gameStarted": self.game_started,
            "mustPlay66": self.must_play_66,
            "isOwner": self.owner_id == player_id,
        }

    def get_potential_points(self, p: Domino, pos: str) -> int:
        if len(self.table) == 0:
            tot = p.total()
            return tot // 5 if (tot > 0 and tot % 5 == 0) else 0

        l = self.table[0]
        r = self.table[-1]
        left_val = l.total() if l.is_double() else l.left
        right_val = r.total() if r.is_double() else r.right

        if pos == "left":
            p_left_end = p.left if p.right == l.left else p.right
            new_left_val = p.total() if p.is_double() else p_left_end
            tot = new_left_val + right_val
            return tot // 5 if (tot > 0 and tot % 5 == 0) else 0
        else:
            p_right_end = p.right if p.left == r.right else p.left
            new_right_val = p.total() if p.is_double() else p_right_end
            tot = left_val + new_right_val
            return tot // 5 if (tot > 0 and tot % 5 == 0) else 0

    async def trigger_bot_turn(self):
        if not self.game_started or self.round_winner:
            return
        curr = self.players[self.turn_idx]
        if curr and curr.is_bot:
            await sio.sleep(1.2)
            await self.execute_bot_move(curr)

    async def execute_bot_move(self, bot: Player):
        playable = [p for p in bot.hand if self.can_play(p)]

        if playable:
            all_moves = []
            for p in playable:
                positions = self.get_pos(p)
                if positions[0] == "any":
                    positions = ["right"]

                for pos in positions:
                    score = 0
                    pts = self.get_potential_points(p, pos)
                    if pts > 0:
                        score += pts * 1000
                    if p.is_double():
                        score += 60
                    score += p.total() * 2

                    if len(self.table) > 0:
                        l = self.table[0]
                        r = self.table[-1]
                        left_val = l.total() if l.is_double() else l.left
                        right_val = r.total() if r.is_double() else r.right

                        if pos == "left":
                            p_left_end = p.left if p.right == l.left else p.right
                            new_left_val = p.total() if p.is_double() else p_left_end
                            resulting_ends = [new_left_val, right_val]
                        else:
                            p_right_end = p.right if p.left == r.right else p.left
                            new_right_val = p.total() if p.is_double() else p_right_end
                            resulting_ends = [left_val, new_right_val]

                        next_idx = (self.turn_idx + 1) % self.mode
                        partner_idx = (self.turn_idx + 2) % self.mode
                        next_player = self.players[next_idx]
                        partner = self.players[partner_idx] if self.mode == 4 else None

                        if next_player and next_player.id in self.blocked_numbers:
                            nb = self.blocked_numbers[next_player.id]
                            for end in resulting_ends:
                                if end in nb:
                                    score += 150
                        if partner and partner.id in self.blocked_numbers:
                            pb = self.blocked_numbers[partner.id]
                            for end in resulting_ends:
                                if end in pb:
                                    score -= 120

                    all_moves.append({"piece": p, "pos": pos, "score": score})

            all_moves.sort(key=lambda m: m["score"], reverse=True)
            selected_move = all_moves[0]
            await self.play_piece(bot.id, selected_move["piece"].to_dict(), selected_move["pos"])
        else:
            if self.mode == 2 and len(self.stock) > 0:
                await self.draw_piece(bot.id)
                await self.broadcast_state()
                await sio.sleep(0.8)
                await self.execute_bot_move(bot)
                return
            else:
                await self.pass_turn(bot.id)

        await self.broadcast_state()


def get_public_rooms():
    public_rooms = []
    for r_id, r in rooms.items():
        if not r.game_started:
            players_count = sum(1 for p in r.players if p and not p.is_bot)
            public_rooms.append({
                "id": r.id,
                "name": r.name,
                "mode": r.mode,
                "players": players_count,
                "hasPassword": bool(r.password),
                "targetScore": r.target_score if r.target_score != math.inf else None,
            })
    return public_rooms


@sio.event
async def connect(sid, environ):
    print(f"Client connected: {sid}")


@sio.event
async def disconnect(sid):
    print(f"Client disconnected: {sid}")
    for room_id, room in list(rooms.items()):
        p_idx = next((i for i, p in enumerate(room.players) if p and p.id == sid), -1)
        if p_idx != -1:
            if not room.game_started:
                room.remove_player(sid)
                if room.owner_id == sid:
                    del rooms[room_id]
                else:
                    await room.broadcast_state()
            else:
                room.players[p_idx].connected = False
                await room.broadcast_state()
            await sio.emit("roomsList", get_public_rooms())
            break


@sio.on("getRooms")
async def handle_get_rooms(sid):
    await sio.emit("roomsList", get_public_rooms(), to=sid)


@sio.on("createRoom")
async def handle_create_room(sid, data):
    room_id = f"{random.randint(100000, 999999)}"
    mode = data.get("mode", 2)
    target_score = data.get("targetScore") or math.inf
    start_with_d6 = data.get("startWithD6", True)
    password = data.get("password", "")

    room = GameRoom(room_id, data.get("name", "Sala sem nome"), mode, target_score, start_with_d6, sid, password)
    room.add_player(sid, data.get("username", "Jogador"), False, None, data.get("playerId"))
    rooms[room_id] = room

    await sio.enter_room(sid, room_id)
    await sio.emit("roomsList", get_public_rooms())
    await sio.emit("gameState", room.get_state_for(sid), to=sid)


@sio.on("joinRoom")
async def handle_join_room(sid, data):
    room_id = data.get("roomId")
    password = data.get("password", "")
    room = rooms.get(room_id)

    if room and not room.game_started:
        if room.password and room.password != password:
            await sio.emit("error", "Senha incorreta", to=sid)
            return
        if room.add_player(sid, data.get("username", "Jogador"), False, None, data.get("playerId")):
            await sio.enter_room(sid, room_id)
            await room.broadcast_state()
            await sio.emit("roomsList", get_public_rooms())
        else:
            await sio.emit("error", "Sala cheia ou não encontrada", to=sid)
    else:
        await sio.emit("error", "Sala indisponível", to=sid)


@sio.on("reconnectPlayer")
async def handle_reconnect_player(sid, data):
    room_id = data.get("roomId")
    player_id = data.get("playerId")
    username = data.get("username", "Jogador")

    room = rooms.get(room_id)
    if room:
        found_idx = next((i for i, p in enumerate(room.players) if p and p.player_id == player_id), -1)
        if found_idx == -1:
            found_idx = next((i for i, p in enumerate(room.players) if p and p.name == username and not p.connected and not p.is_bot), -1)

        if found_idx != -1:
            old_sid = room.players[found_idx].id
            room.players[found_idx].id = sid
            room.players[found_idx].connected = True
            room.players[found_idx].player_id = player_id

            if room.owner_id == old_sid:
                room.owner_id = sid

            await sio.enter_room(sid, room_id)
            await sio.emit("gameState", room.get_state_for(sid), to=sid)
            await room.broadcast_state()
            await room.log(f"⚡ {username} reconectou-se e retomou o andamento!")
            return

    await sio.emit("reconnectFailed", {"roomId": room_id}, to=sid)


@sio.on("addBot")
async def handle_add_bot(sid, data):
    room = rooms.get(data.get("roomId"))
    if room and room.owner_id == sid and not room.game_started:
        slot = int(data["slot"]) if "slot" in data and data["slot"] is not None else None
        room.add_bot(slot)
        await room.broadcast_state()


@sio.on("removeBot")
async def handle_remove_bot(sid, data):
    room = rooms.get(data.get("roomId"))
    if room and room.owner_id == sid and not room.game_started:
        room.remove_bot(data.get("slot"))
        await room.broadcast_state()


@sio.on("movePlayer")
async def handle_move_player(sid, data):
    room = rooms.get(data.get("roomId"))
    if room and not room.game_started:
        if room.move_player(sid, data.get("slot")):
            await room.broadcast_state()


@sio.on("startGame")
async def handle_start_game(sid, data):
    room = rooms.get(data.get("roomId"))
    if room and room.owner_id == sid and not room.game_started:
        res = await room.start_game()
        if "error" in res:
            await sio.emit("error", res["error"], to=sid)
        else:
            await room.broadcast_state()


@sio.on("playPiece")
async def handle_play_piece(sid, data):
    room = rooms.get(data.get("roomId"))
    if room and room.game_started:
        res = await room.play_piece(sid, data.get("piece"), data.get("pos"))
        if "error" in res:
            await sio.emit("error", res["error"], to=sid)
        else:
            await room.broadcast_state()


@sio.on("drawPiece")
async def handle_draw_piece(sid, data):
    room = rooms.get(data.get("roomId"))
    if room and room.game_started:
        await room.draw_piece(sid)
        await room.broadcast_state()


@sio.on("passTurn")
async def handle_pass_turn(sid, data):
    room = rooms.get(data.get("roomId"))
    if room and room.game_started:
        await room.pass_turn(sid)
        await room.broadcast_state()


@sio.on("sendMessage")
async def handle_send_message(sid, data):
    room = rooms.get(data.get("roomId"))
    if room:
        sender_name = "Jogador"
        for p in room.players:
            if p and p.id == sid:
                sender_name = p.name
                break
        msg = str(data.get("message", "")).strip()
        if msg:
            await sio.emit("chatMessage", {
                "senderId": sid,
                "senderName": sender_name,
                "message": msg,
            }, room=data.get("roomId"))


@sio.on("nextRound")
async def handle_next_round(sid, data):
    room = rooms.get(data.get("roomId"))
    if room and room.round_winner and room.owner_id == sid:
        if room.team_scores[0] >= room.target_score or room.team_scores[1] >= room.target_score:
            room.match_count += 1
            winner_team = 0 if room.team_scores[0] > room.team_scores[1] else 1
            room.match_history.append({
                "match": room.match_count,
                "winnerTeam": winner_team,
                "score0": room.team_scores[0],
                "score1": room.team_scores[1],
            })
            room.team_scores = [0, 0]
            room.round_winner = None

        await room.start_round()
        await room.broadcast_state()


# Serve static files
dist_dir = os.path.join(os.path.dirname(__file__), "dist")

async def index_handler(request):
    index_file = os.path.join(dist_dir, "index.html") if os.path.exists(os.path.join(dist_dir, "index.html")) else os.path.join(os.path.dirname(__file__), "index.html")
    return web.FileResponse(index_file)

app.router.add_get("/", index_handler)

if os.path.exists(dist_dir):
    app.router.add_static("/assets", os.path.join(dist_dir, "assets"))

app.router.add_get("/{tail:.*}", index_handler)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=3000)
